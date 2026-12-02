
# 这个模块统一封装访问习讯云接口时使用的 HTTP 客户端。
# 主路径优先使用 curl_cffi，请求失败时再回退到系统 curl，尽量提高不同环境下的连通稳定性。
from __future__ import annotations

import os
import json
import subprocess
from typing import Any
from urllib.parse import urlencode

from curl_cffi import requests as curl_requests

from api.endpoints import EndpointDefinition
from core.models import ApiCallResult
from support.response_recorder import ResponseRecorder


class ApiClient:
    # 所有业务接口请求都通过这个对象发出。
    def __init__(
        self, timeout_seconds: int, response_recorder: ResponseRecorder
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.response_recorder = response_recorder

    def request(
        self,
        endpoint: EndpointDefinition,
        stage: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> ApiCallResult:
        # 每次请求都会先整理一份请求摘要。
        request_headers = {**endpoint.headers, **(headers or {})}
        request_summary = {
            "method": endpoint.method,
            "url": endpoint.url,
            "params": params or {},
            "data": data or {},
            "headers": request_headers,
        }

        try:
            response = curl_requests.request(
                method=endpoint.method,
                url=endpoint.url,
                headers=request_headers,
                params=params,
                data=data,
                timeout=self.timeout_seconds,
                impersonate="chrome124",
                allow_redirects=True,
            )
            raw_text = response.text

            # 接口诊断信息
            print(f"[接口诊断] 接口名称: {endpoint.name}")
            print(f"[接口诊断] 请求地址: {endpoint.url}")
            print(f"[接口诊断] HTTP 状态码: {response.status_code}")
            print(
                f"[接口诊断] Content-Type: "
                f"{response.headers.get('Content-Type', '未知')}"
            )
            print(f"[接口诊断] 响应长度: {len(raw_text)}")
            print(f"[接口诊断] 响应内容预览: {raw_text[:1200]}")

            parsed_json = None
            try:
                parsed_json = response.json()
            except Exception:
                parsed_json = None

            # 无论响应正文能否解析成 JSON，都记录原始内容。
            self.response_recorder.record(
                stage=stage,
                endpoint_name=endpoint.name,
                request_summary=request_summary,
                response_payload=parsed_json,
                raw_text=raw_text,
                error_text="",
            )
            return ApiCallResult(
                endpoint_name=endpoint.name,
                http_status=response.status_code,
                raw_text=raw_text,
                json_body=parsed_json,
                error_text="",
            )

        except Exception as exc:
            # 主请求失败时，尝试使用系统 curl 回退。
            fallback_result = self._request_with_curl_binary(
                endpoint,
                stage,
                request_summary,
                params,
                data,
                request_headers,
                str(exc),
            )
            if fallback_result is not None:
                return fallback_result

            error_text = str(exc)
            self.response_recorder.record(
                stage=stage,
                endpoint_name=endpoint.name,
                request_summary=request_summary,
                response_payload=None,
                raw_text="",
                error_text=error_text,
            )
            return ApiCallResult(
                endpoint_name=endpoint.name,
                http_status=None,
                raw_text="",
                json_body=None,
                error_text=error_text,
            )

    def close(self) -> None:
        # 当前实现没有需要额外释放的长连接资源。
        return None

    def _request_with_curl_binary(
        self,
        endpoint: EndpointDefinition,
        stage: str,
        request_summary: dict[str, Any],
        params: dict[str, Any] | None,
        data: dict[str, Any] | None,
        headers: dict[str, str],
        original_error_text: str,
    ) -> ApiCallResult | None:
        # Python 层请求失败时，改用系统 curl 再尝试一次。
        curl_binary = "curl.exe" if os.name == "nt" else "curl"
        url = endpoint.url

        if params:
            query_string = urlencode(params, doseq=True)
            connector = "&" if "?" in url else "?"
            url = f"{url}{connector}{query_string}"

        curl_args = [
            curl_binary,
            "-sS",
            "-L",
            "-X",
            endpoint.method,
            "--connect-timeout",
            str(self.timeout_seconds),
            "--max-time",
            str(self.timeout_seconds),
            url,
            "-w",
            "\n__CURL_STATUS__:%{http_code}",
        ]

        for header_name, header_value in headers.items():
            curl_args.extend(["-H", f"{header_name}: {header_value}"])

        if endpoint.method.upper() == "POST" and data:
            curl_args.extend(["--data", urlencode(data, doseq=True)])

        try:
            completed = subprocess.run(
                curl_args,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except Exception:
            return None

        stdout_text = completed.stdout or ""
        stderr_text = completed.stderr or ""

        if "__CURL_STATUS__:" not in stdout_text:
            return None

        raw_text, status_line = stdout_text.rsplit(
            "\n__CURL_STATUS__:", 1
        )

        http_status = None
        try:
            http_status = int(status_line.strip())
        except ValueError:
            http_status = None

        # 备用 curl 接口诊断信息
        print(f"[接口诊断] 接口名称: {endpoint.name}（系统 curl 回退）")
        print(f"[接口诊断] 请求地址: {url}")
        print(f"[接口诊断] HTTP 状态码: {http_status}")
        print(f"[接口诊断] 响应长度: {len(raw_text)}")
        print(f"[接口诊断] 响应内容预览: {raw_text[:1200]}")

        parsed_json = None
        try:
            parsed_json = json.loads(raw_text)
        except Exception:
            parsed_json = None

        combined_error_text = f"curl_cffi 异常: {original_error_text}"
        if completed.returncode != 0 and stderr_text:
            combined_error_text = (
                f"{combined_error_text}；系统 curl 异常: "
                f"{stderr_text.strip()}"
            )

        self.response_recorder.record(
            stage=stage,
            endpoint_name=f"{endpoint.name}，系统 curl 回退",
            request_summary=request_summary,
            response_payload=parsed_json,
            raw_text=raw_text,
            error_text="" if http_status else combined_error_text,
        )
        return ApiCallResult(
            endpoint_name=endpoint.name,
            http_status=http_status,
            raw_text=raw_text,
            json_body=parsed_json,
            error_text="" if http_status else combined_error_text,
        )


def format_business_error(result: ApiCallResult) -> str:
    # 统一整理接口错误说明。
    if result.error_text:
        return f"{result.endpoint_name} 请求异常: {result.error_text}"
    if result.http_status is None:
        return f"{result.endpoint_name} 未拿到 HTTP 状态码"
    if not isinstance(result.json_body, dict):
        return f"{result.endpoint_name} 返回的不是合法 JSON 响应"
    return f"{result.endpoint_name} 返回业务码 {result.code}，消息为 {result.message}"
