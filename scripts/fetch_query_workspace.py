"""Fetch one original-session result on POSIX. Pipe the execute_query JSON to stdin."""

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

MIMES = {"csv": "text/csv", "parquet": "application/vnd.apache.parquet"}


def require(condition):
    if not condition:
        raise ValueError


def unique_keys(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def receipt(fmt):
    data = json.load(sys.stdin, object_pairs_hook=unique_keys)
    require(isinstance(data, dict) and "error" not in data and data.get("isError", False) is False)
    if "result" in data:
        result = data["result"]
        require(isinstance(result, dict) and result.get("isError", False) is False)
        data = result["structuredContent"]
    require(isinstance(data, dict) and data["status"] == "succeeded")
    execution = data["query_exec_id"]
    digest = data[f"{fmt}_sha256"]
    require(re.fullmatch("[a-f0-9]{32}", execution))
    require(re.fullmatch("[a-f0-9]{64}", digest))
    return execution, digest


def connect(origin):
    # Direct connection only. Never forward session headers through redirects or proxies.
    require(origin.isascii() and origin.isprintable())
    site = urlsplit(origin)
    require(site.hostname and site.username is None and site.path in ("", "/"))
    require(not site.query and not site.fragment and not re.search(r"[\\%\s]", origin))
    if site.scheme == "https":
        return http.client.HTTPSConnection(site.hostname, site.port, timeout=30)
    require(site.scheme == "http" and site.hostname in ("127.0.0.1", "::1"))
    return http.client.HTTPConnection(site.hostname, site.port, timeout=30)


def verify_headers(response, execution, digest, fmt):
    headers = response.headers
    require(response.status == 200 and headers.get_content_type() == MIMES[fmt])
    require(len(headers.get_all("Content-Type", [])) == 1)
    require(headers.get_all("X-Query-Exec-Id") == [execution])
    require(headers.get_all("X-Content-SHA256") == [digest])
    require("Transfer-Encoding" not in headers and "Content-Encoding" not in headers)
    lengths = headers.get_all("Content-Length", [])
    require(len(lengths) == 1 and re.fullmatch("[1-9][0-9]*", lengths[0]))
    return int(lengths[0])


@contextmanager
def private_directory(path):
    # Pin every path component. A link in an ancestor must not redirect publication.
    require(os.name == "posix" and ".." not in path.parts)
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor or ".", flags)
    try:
        for part in path.parts:
            if part == path.anchor:
                continue
            try:
                child = os.open(part, flags, dir_fd=directory)
            except FileNotFoundError:
                os.mkdir(part, mode=0o700, dir_fd=directory)
                child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        require(info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700)
        yield directory
    finally:
        os.close(directory)


def publish(response, length, expected, directory, name):
    temp = "." + secrets.token_hex(16)
    flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            digest = hashlib.sha256()
            while chunk := response.read(65536):
                digest.update(chunk)
                file.write(chunk)
            require(file.tell() == length and digest.hexdigest() == expected)
            file.flush()
            os.fsync(file.fileno())
        # A hard link publishes only complete bytes and fails if a concurrent fetch won.
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=directory)


class TokenConflict(ValueError):
    pass


def fetch(args):
    token = os.environ.get("SEMANTICA_MCP_TOKEN", "")
    legacy = os.environ.get("SEMANTICA_SA_TOKEN", "")
    if token and legacy and token != legacy:
        raise TokenConflict
    token = token or legacy
    session = os.environ["SEMANTICA_MCP_SESSION_ID"]
    require(re.fullmatch(r"[A-Za-z0-9._-]+", token))
    require(re.fullmatch(r"[A-Za-z0-9_-]+", session))
    execution, digest = receipt(args.format)
    query = urlencode({"project_id": args.project_id, "format": args.format})
    url = f"/api/v1/chat/queries/{execution}/workspace?{query}"
    headers = {"Authorization": "Bearer " + token, "Mcp-Session-Id": session}
    name = f"{execution}.{args.format}"
    with private_directory(args.workspace) as directory, closing(connect(args.origin)) as client:
        client.request("GET", url, headers=headers)
        with client.getresponse() as response:
            length = verify_headers(response, execution, digest, args.format)
            publish(response, length, digest, directory, name)
    return args.workspace / name


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Inject SEMANTICA_MCP_SESSION_ID and SEMANTICA_MCP_TOKEN via the environment. "
            "SEMANTICA_SA_TOKEN is also accepted. Nonempty tokens must match."
        ),
    )
    parser.add_argument("--origin", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--format", required=True, choices=("csv", "parquet"))
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(fetch(args))
    except TokenConflict:
        print("SEMANTICA_MCP_TOKEN 与 SEMANTICA_SA_TOKEN 冲突，请保留原会话令牌。", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, RecursionError, http.client.HTTPException):
        print("下载失败，请核对原会话、授权、摘要和工作目录。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
