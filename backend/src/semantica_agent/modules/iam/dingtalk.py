"""DingTalk OAuth2 HTTP adapter and identity profile protocol."""

import json
import urllib.error
import urllib.request
from typing import Protocol

from pydantic import BaseModel

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError


class DingTalkProfile(BaseModel):
    """Normalized enterprise identity returned by DingTalk userinfo API."""

    union_id: str
    open_id: str | None = None
    corp_id: str | None = None
    display_name: str


class DingTalkClient(Protocol):
    """Protocol implemented by real and test DingTalk OAuth exchange clients."""

    def exchange_code_for_profile(
        self,
        *,
        auth_code: str,
        redirect_uri: str,
    ) -> DingTalkProfile:
        """Exchange an authorization code for a verified enterprise DingTalk profile."""
        ...


class HttpDingTalkClient:
    """DingTalk OAuth2 API v1.0 HTTP client without leaking secrets in errors."""

    def __init__(self, settings: Settings, *, timeout_seconds: float = 10.0) -> None:
        self._settings = settings
        self._timeout = timeout_seconds

    def _post_json(self, url: str, body: dict[str, object]) -> dict[str, object]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        return self._send_json(req)

    def _get_json(self, url: str, headers: dict[str, str]) -> dict[str, object]:
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", **headers},
            method="GET",
        )
        return self._send_json(req)

    def _send_json(self, req: urllib.request.Request) -> dict[str, object]:
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, UnicodeDecodeError) as exc:
            raise AppError(
                status_code=502,
                code="AUTH_DINGTALK_EXCHANGE_FAILED",
                message="DingTalk authentication exchange failed",
            ) from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AppError(
                status_code=502,
                code="AUTH_DINGTALK_EXCHANGE_FAILED",
                message="DingTalk authentication exchange failed",
            ) from exc
        if not isinstance(parsed, dict):
            raise AppError(
                status_code=502,
                code="AUTH_DINGTALK_EXCHANGE_FAILED",
                message="DingTalk authentication exchange failed",
            )
        return parsed

    def exchange_code_for_profile(
        self,
        *,
        auth_code: str,
        redirect_uri: str,
    ) -> DingTalkProfile:
        """Exchange `auth_code` for DingTalk accessToken and read `/v1.0/contact/users/me`."""
        _ = redirect_uri
        if not self._settings.dingtalk_client_id or not self._settings.dingtalk_client_secret:
            raise AppError(
                status_code=503,
                code="AUTH_DINGTALK_NOT_CONFIGURED",
                message="DingTalk OAuth client credentials are not configured",
            )

        base = self._settings.dingtalk_api_base_url.rstrip("/")
        token_payload = self._post_json(
            f"{base}/v1.0/oauth2/userAccessToken",
            {
                "clientId": self._settings.dingtalk_client_id,
                "clientSecret": self._settings.dingtalk_client_secret,
                "code": auth_code,
                "grantType": "authorization_code",
            },
        )
        access_token = token_payload.get("accessToken")
        if not isinstance(access_token, str) or not access_token.strip():
            raise AppError(
                status_code=502,
                code="AUTH_DINGTALK_EXCHANGE_FAILED",
                message="DingTalk authentication exchange failed",
            )

        user_payload = self._get_json(
            f"{base}/v1.0/contact/users/me",
            {"x-acs-dingtalk-access-token": access_token.strip()},
        )
        union_id = user_payload.get("unionId") or user_payload.get("unionid")
        if not isinstance(union_id, str) or not union_id.strip():
            raise AppError(
                status_code=502,
                code="AUTH_DINGTALK_EXCHANGE_FAILED",
                message="DingTalk authentication exchange failed",
            )

        open_id = user_payload.get("openId") or user_payload.get("openid")
        corp_id = user_payload.get("corpId") or user_payload.get("corpid")
        nick = user_payload.get("nick") or user_payload.get("name")
        display_name = nick.strip() if isinstance(nick, str) and nick.strip() else "钉钉成员"

        return DingTalkProfile(
            union_id=union_id.strip(),
            open_id=open_id.strip() if isinstance(open_id, str) and open_id.strip() else None,
            corp_id=corp_id.strip() if isinstance(corp_id, str) and corp_id.strip() else None,
            display_name=display_name,
        )
