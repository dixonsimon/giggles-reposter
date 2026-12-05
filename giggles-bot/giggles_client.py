import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, Optional, Tuple, Any
import requests

from config import load_config, SESSION_FILE
from logger import log


def base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def create_pkce_pair() -> Tuple[str, str]:
    verifier = base64url(secrets.token_bytes(32))
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64url(digest)
    return verifier, challenge


def decode_jwt_payload(token: str) -> Dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload_segment = parts[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_segment.encode("utf-8")).decode("utf-8"))
    except Exception:
        return {}


class GigglesClient:
    def __init__(self):
        self.config = load_config()

    def get_session(self) -> Dict[str, Any]:
        if not SESSION_FILE.exists():
            return {}
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_session(self, session: Dict[str, Any]) -> None:
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(session, f, indent=2)

    def clear_session(self) -> None:
        if SESSION_FILE.exists():
            try:
                os.remove(SESSION_FILE)
            except OSError:
                pass

    def get_token(self) -> str:
        session = self.get_session()
        token = session.get("access_token", "")
        expires_at = session.get("expires_at", 0)
        # If expired or expiring within 60s, refresh if refresh_token available
        if token and expires_at and (expires_at - time.time() < 60):
            if session.get("refresh_token"):
                log("Access token expired or expiring soon; attempting refresh...", "INFO")
                refreshed = self.refresh_token()
                if refreshed:
                    return refreshed.get("access_token", "")
        return token

    def is_authenticated(self) -> bool:
        session = self.get_session()
        token = session.get("access_token", "")
        if not token:
            return False
        expires_at = session.get("expires_at", 0)
        if expires_at and expires_at <= time.time() and not session.get("refresh_token"):
            return False
        return True

    def get_user_info(self) -> Dict[str, Any]:
        session = self.get_session()
        token = session.get("access_token", "")
        if not token:
            return {"authenticated": False}
        claims = decode_jwt_payload(token)
        user_meta = claims.get("user_metadata", {})
        return {
            "authenticated": True,
            "user_id": claims.get("sub"),
            "email": claims.get("email") or user_meta.get("email"),
            "name": user_meta.get("full_name") or user_meta.get("name") or claims.get("email"),
            "avatar": user_meta.get("avatar_url") or user_meta.get("picture"),
            "expires_at": session.get("expires_at"),
            "expired": bool(session.get("expires_at")) and session["expires_at"] <= time.time()
        }

    def exchange_pkce(self, auth_code: str, code_verifier: str) -> Dict[str, Any]:
        conf = load_config()
        supabase_url = conf["supabase_url"].rstrip("/")
        anon_key = conf["supabase_anon_key"]

        url = f"{supabase_url}/auth/v1/token?grant_type=pkce"
        headers = {
            "apikey": anon_key,
            "Content-Type": "application/json"
        }
        payload = {
            "auth_code": auth_code,
            "code_verifier": code_verifier
        }
        res = requests.post(url, headers=headers, json=payload, timeout=20)
        try:
            data = res.json()
        except ValueError:
            data = {}
        if not res.ok:
            raise Exception(data.get("error_description") or data.get("error") or f"Auth failed with {res.status_code}")

        expires_in = data.get("expires_in", 3600)
        session = {
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token", ""),
            "expires_at": int(time.time()) + expires_in,
            "token_type": data.get("token_type", "bearer"),
            "user": data.get("user", {})
        }
        self.save_session(session)
        log("Successfully authenticated with Giggles!", "SUCCESS")
        return session

    def refresh_token(self) -> Optional[Dict[str, Any]]:
        session = self.get_session()
        refresh_token = session.get("refresh_token")
        if not refresh_token:
            log("No refresh token available to refresh session", "WARN")
            return None

        conf = load_config()
        supabase_url = conf["supabase_url"].rstrip("/")
        anon_key = conf["supabase_anon_key"]

        url = f"{supabase_url}/auth/v1/token?grant_type=refresh_token"
        headers = {
            "apikey": anon_key,
            "Content-Type": "application/json"
        }
        payload = {"refresh_token": refresh_token}
        try:
            res = requests.post(url, headers=headers, json=payload, timeout=20)
        except requests.RequestException as e:
            log(f"Token refresh failed: {e}", "ERROR")
            return None
        if not res.ok:
            log(f"Token refresh failed: {res.status_code} {res.text[:200]}", "ERROR")
            return None

        data = res.json()
        expires_in = data.get("expires_in", 3600)
        session.update({
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token", refresh_token),
            "expires_at": int(time.time()) + expires_in
        })
        self.save_session(session)
        log("Token refreshed successfully", "INFO")
        return session

    def _api_request(self, method: str, path: str, **kwargs) -> requests.Response:
        token = self.get_token()
        if not token:
            raise Exception("Not signed in to Giggles. Connect your account first.")
        conf = load_config()
        base_url = conf["giggles_api_base_url"].rstrip("/")
        url = f"{base_url}{path}"
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Accept", "application/json")
        res = requests.request(method, url, headers={**headers, "Authorization": f"Bearer {token}"}, timeout=30, **kwargs)
        # The server may reject a token before our local expiry estimate; refresh once and retry.
        if res.status_code == 401 and self.get_session().get("refresh_token"):
            refreshed = self.refresh_token()
            if refreshed and refreshed.get("access_token"):
                res = requests.request(
                    method, url,
                    headers={**headers, "Authorization": f"Bearer {refreshed['access_token']}"},
                    timeout=30, **kwargs
                )
        return res

    def get_me(self) -> Dict[str, Any]:
        res = self._api_request("GET", "/api/v3/users/me")
        if res.ok:
            return res.json()
        # Fallback to /api/user/profile
        res2 = self._api_request("GET", "/api/user/profile")
        if res2.ok:
            return res2.json()
        raise Exception(f"Failed to fetch profile: {res.status_code} {res.text}")

    def get_feed(self, limit: int = 20) -> Dict[str, Any]:
        res = self._api_request("GET", f"/api/v3/feed?limit={limit}")
        if res.ok:
            return res.json()
        raise Exception(f"Failed to fetch feed: {res.status_code} {res.text}")

    def get_user_posts(self, user_id: str, limit: int = 30) -> Dict[str, Any]:
        res = self._api_request("GET", f"/api/v3/users/{user_id}/posts?limit={limit}")
        if res.ok:
            return res.json()
        raise Exception(f"Failed to fetch user posts: {res.status_code} {res.text}")

    def publish_post(self, video_path: Path, caption: str, thumbnail_path: Optional[Path] = None, extra_params: Optional[Dict] = None) -> Dict[str, Any]:
        """
        Publishes a video to Giggles:
        1. Request presigned R2 upload URL for video via POST /api/uploads/presign (kind: 'post-media')
        2. Upload binary MP4 file via HTTP PUT to uploadUrl
        3. If thumbnail exists, upload thumbnail via POST /api/uploads/presign (kind: 'thumbnail') + HTTP PUT
        4. Finalize post via POST /api/posts/upload
        """
        if not video_path.exists():
            raise FileNotFoundError(f"Video file not found: {video_path}")

        token = self.get_token()
        if not token:
            raise Exception("Cannot publish: Not logged in to Giggles.")

        # Step 1: Presigned upload URL for video
        log("Requesting presigned upload URL for video from Giggles...", "INFO")
        presign_res = self._api_request("POST", "/api/uploads/presign", json={
            "kind": "post-media",
            "contentType": "video/mp4"
        })
        if presign_res.status_code == 429:
            raise Exception(f"Rate limited (429): {presign_res.text[:300]}")
        if not presign_res.ok:
            raise Exception(f"Failed to get video presigned URL: {presign_res.status_code} {presign_res.text}")

        presign_data = presign_res.json()
        if isinstance(presign_data, dict):
            if "message" in presign_data and ("rate" in str(presign_data["message"]).lower() or "limit" in str(presign_data["message"]).lower()):
                raise Exception(f"Rate limited: {presign_data['message']}")
            if "error" in presign_data and not presign_data.get("uploadUrl"):
                raise Exception(f"Giggles upload error: {presign_data['error']}")

        video_upload_url = presign_data.get("uploadUrl") if isinstance(presign_data, dict) else None
        video_public_url = presign_data.get("publicUrl") if isinstance(presign_data, dict) else None
        if not video_upload_url or not video_public_url:
            err_msg = presign_data.get("message") or presign_data.get("error") or str(presign_data) if isinstance(presign_data, dict) else str(presign_data)
            raise Exception(f"Giggles upload URL error: {err_msg}")

        # Step 2: Upload video bytes to R2
        log(f"Uploading video ({video_path.stat().st_size / (1024*1024):.1f} MB) to storage...", "INFO")
        req_headers = presign_data.get("requiredHeaders", {}) or {}
        headers = {"Content-Type": "video/mp4", **req_headers}
        with open(video_path, "rb") as f:
            put_res = requests.put(video_upload_url, data=f, headers=headers, timeout=300)
            if not put_res.ok:
                raise Exception(f"Video storage upload failed: {put_res.status_code} {put_res.text[:200]}")
        log("Video uploaded to storage successfully.", "SUCCESS")

        # Step 3: (Optional) Upload thumbnail if provided
        thumb_public_url = None
        if thumbnail_path and thumbnail_path.exists():
            try:
                log("Requesting presigned upload URL for thumbnail...", "INFO")
                thumb_ct = "image/png" if thumbnail_path.suffix.lower() == ".png" else "image/jpeg"
                t_presign = self._api_request("POST", "/api/uploads/presign", json={
                    "kind": "thumbnail",
                    "contentType": thumb_ct
                })
                if t_presign.ok:
                    t_data = t_presign.json()
                    t_upload_url = t_data.get("uploadUrl")
                    t_req_headers = t_data.get("requiredHeaders", {}) or {}
                    thumb_public_url = t_data.get("publicUrl")
                    if t_upload_url:
                        with open(thumbnail_path, "rb") as tf:
                            t_put = requests.put(t_upload_url, data=tf, headers={"Content-Type": thumb_ct, **t_req_headers}, timeout=60)
                            if t_put.ok:
                                log("Thumbnail uploaded successfully.", "INFO")
            except Exception as te:
                log(f"Thumbnail upload failed (non-critical): {te}", "WARN")

        # Step 4: Finalize post creation
        log("Finalizing post with Giggles...", "INFO")
        post_payload = {
            "media_url": video_public_url,
            "post_description": caption,
            "allow_comments": True,
            **(extra_params or {})
        }
        if thumb_public_url:
            post_payload["video_thumbnail"] = thumb_public_url

        create_res = self._api_request("POST", "/api/posts/upload", json=post_payload)
        if create_res.status_code == 429:
            raise Exception(f"Rate limited (429): {create_res.text[:300]}")
        if not create_res.ok:
            raise Exception(f"Post creation failed: {create_res.status_code} {create_res.text}")

        res_data = create_res.json()
        log(f"Post created successfully! Post ID: {res_data.get('post_id')}", "SUCCESS")
        return {
            "success": True,
            "post_id": res_data.get("post_id"),
            "job_id": res_data.get("job_id"),
            "media_url": video_public_url,
            "response": res_data
        }
