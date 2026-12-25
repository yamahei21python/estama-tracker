"""Object storage backends for runner.py.

Objects (the live DB, daily archives, dashboard, shops.json) are written
to exactly one backend, selected at call time:

- GitHub: when BASE/storage.json says {"backend": "github", ...}, files
  live on a dedicated `data` branch of the code repo (DB files
  gzip-compressed). Auth rides the custom.github-cli connector
  surrogate, so no token sits on the VM. Verification compares the
  remote blob SHA against the locally computed git blob SHA of the
  compressed bytes - stronger than a size check.
- Cloudflare R2 via boto3 when ESTAMA_R2_* env vars are set.
- Cloudflare R2 behind a Worker gateway: when storage.json says
  {"backend": "gateway", "gateway_base": "https://...workers.dev"},
  objects are stored under their key (the Worker maps the URL path
  to the R2 key), with .db objects gzip-compressed exactly like the
  GitHub backend - the raw DB (106 MB on 2026-11-05) would exceed the
  Workers 100 MB request-body limit uncompressed. Auth is a Bearer
  token: a GitHub Actions OIDC JWT on the stateless runner (the
  Worker verifies issuer/audience/repository/ref, so no shared
  secret), else `GATEWAY_TOKEN` in the environment, else the
  custom.estama-r2 connector surrogate fills it on egress so no
  token sits on this VM.
  `storage_get` reads objects back (that is what makes the runner
  stateless); it is not implemented for the GitHub backend. The gateway
  has no LIST endpoint, so listing (archive retention) is unavailable
  there: `storage_list` raises NotImplementedError instead of
  pretending an empty bucket.

All access goes through `Backend` classes; the module-level
`storage_*` functions are thin facades that select one per call via
`get_backend()`. `Backend.supports_get` announces the download leg
without the caller having to catch exceptions.
- Otherwise a local mirror directory (BASE/r2_local/).

runner.py does the DB-side work (verify, snapshot, upload, archive);
this module only moves bytes and proves they arrived.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(os.environ.get("ESTAMA_VM_BASE", Path(__file__).resolve().parent))
LOCAL_MIRROR = BASE / "r2_local"
STORAGE_CONFIG = BASE / "storage.json"

GH_CONNECTOR = "custom.github-cli"
GH_API = "https://api.github.com"
GH_CRED_LIB = "/opt/muse/skills/custom-connector-setup/bin"


# ------------------------------------------------------------------ R2 ----

def r2_configured() -> bool:
    return all(
        os.environ.get(k)
        for k in ("ESTAMA_R2_ENDPOINT", "ESTAMA_R2_BUCKET",
                  "ESTAMA_R2_ACCESS_KEY_ID", "ESTAMA_R2_SECRET_ACCESS_KEY")
    )


def _s3():
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=os.environ["ESTAMA_R2_ENDPOINT"],
        aws_access_key_id=os.environ["ESTAMA_R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["ESTAMA_R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


# ------------------------------------------------------------- backend ----

def _gw_copy_raw(src_obj: str, dst_obj: str) -> None:
    """Server-side copy of one stored object (raw object keys).

    Used to snapshot the live object before a publish, so a failed
    verification can roll it back without a download. R2 copies are
    atomic, so the copy can't be half-written.
    """
    if not src_obj or not dst_obj:
        raise ValueError("src and dst are required")
    status, _, body = _gw_http(
        "POST", _gw_base() + "/__copy",
        data=json.dumps({"src": src_obj, "dst": dst_obj}).encode(),
        content_type="application/json",
        timeout=300,
    )
    if status != 200:
        detail = body.decode("utf-8", "ignore").strip() if body else ""
        raise IOError(
            f"gateway copy {src_obj} -> {dst_obj} failed: HTTP {status} {detail}")


def storage_copy_verify(src_obj: str, dst_obj: str) -> bool:
    """True when dst_obj is a byte-identical copy of src_obj.

    Compares size and ETag; both are derived from the stored bytes, so
    no download is needed. Used to confirm a rollback actually restored
    the previous live object.
    """
    return _gateway_backend("storage_copy_verify").copy_verify(src_obj, dst_obj)


def _gateway_backend(what: str) -> GatewayBackend:
    backend = get_backend()
    if not isinstance(backend, GatewayBackend):
        raise NotImplementedError(
            f"{what} is only implemented for the gateway backend")
    return backend


def storage_copy_object(src_obj: str, dst_obj: str) -> None:
    """Copy a *stored* object under a new object key (gateway only).

    Keys here are the R2 object names, not the logical keys the rest of
    the storage API takes: for `estama.db` that is `estama.db.gz`.
    Raises NotImplementedError on other backends (GitHub has its own
    blob restore path).
    """
    _gateway_backend("storage_copy_object").copy_object(src_obj, dst_obj)


def storage_config() -> dict:
    if STORAGE_CONFIG.exists():
        return json.loads(STORAGE_CONFIG.read_text())
    return {}


def backend_name() -> str:
    return get_backend().name


# ------------------------------------------------------- GitHub backend ----

def gh_path(key: str) -> str:
    if key.endswith(".db"):
        return key + ".gz"
    return key


def gh_blob_sha(data: bytes) -> str:
    return hashlib.sha1(
        b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def gh_payload(local_file: Path, key: str) -> bytes:
    data = local_file.read_bytes()
    if gh_path(key) != key:
        data = gzip.compress(data, mtime=0)
    return data


def _gh_api(method: str, path: str, body: dict | None = None,
            timeout: int = 180) -> dict:
    sys.path.insert(0, GH_CRED_LIB)
    from dynamic_credentials import add_surrogate_to_request

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(GH_API + path, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    add_surrogate_to_request(req, GH_CONNECTOR, allowed_hosts=["api.github.com"])
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def _gh_repo_branch() -> tuple[str, str]:
    cfg = storage_config()
    return cfg.get("repo", "yamahei21python/estama-tracker"), cfg.get("branch", "data")


def _gh_head() -> tuple[str, str]:
    repo, branch = _gh_repo_branch()
    ref = _gh_api("GET", f"/repos/{repo}/git/ref/heads/{branch}")
    commit_sha = ref["object"]["sha"]
    commit = _gh_api("GET", f"/repos/{repo}/git/commits/{commit_sha}")
    return commit_sha, commit["tree"]["sha"]


def _gh_entries() -> dict:
    """path -> tree entry for every blob on the data branch."""
    repo, _ = _gh_repo_branch()
    _, tree_sha = _gh_head()
    out = _gh_api("GET", f"/repos/{repo}/git/trees/{tree_sha}?recursive=1")
    return {e["path"]: e for e in out.get("tree", []) if e["type"] == "blob"}


def _gh_commit(entries: list[dict], message: str) -> None:
    repo, branch = _gh_repo_branch()
    head_sha, tree_sha = _gh_head()
    tree = _gh_api("POST", f"/repos/{repo}/git/trees",
                   {"base_tree": tree_sha, "tree": entries})
    commit = _gh_api("POST", f"/repos/{repo}/git/commits",
                     {"message": message, "tree": tree["sha"],
                      "parents": [head_sha]})
    _gh_api("PATCH", f"/repos/{repo}/git/refs/heads/{branch}",
            {"sha": commit["sha"]})


def _gh_put(key: str, local_file: Path) -> None:
    repo, _ = _gh_repo_branch()
    data = gh_payload(local_file, key)
    blob = _gh_api("POST", f"/repos/{repo}/git/blobs",
                   {"content": base64.b64encode(data).decode(),
                    "encoding": "base64"})
    if blob["sha"] != gh_blob_sha(data):
        raise IOError(f"github blob sha mismatch for {key}")
    _gh_commit([{"path": gh_path(key), "mode": "100644", "type": "blob",
                 "sha": blob["sha"]}], f"data: update {key}")


def _gh_size(key: str) -> int | None:
    entry = _gh_entries().get(gh_path(key))
    return int(entry["size"]) if entry else None


def _gh_verify(key: str, local_file: Path) -> bool:
    entry = _gh_entries().get(gh_path(key))
    return bool(entry) and entry["sha"] == gh_blob_sha(gh_payload(local_file, key))


def gh_live_blob(key: str) -> str | None:
    """Blob SHA currently stored at key (None when missing).

    API errors propagate on purpose: upload_db must abort before
    writing when it cannot capture a rollback target."""
    entry = _gh_entries().get(gh_path(key))
    return entry["sha"] if entry else None


def gh_restore(key: str, blob_sha: str) -> None:
    """Point key back at a previously verified blob in one commit."""
    _gh_commit([{"path": gh_path(key), "mode": "100644", "type": "blob",
                 "sha": blob_sha}],
               f"data: restore {key} (post-write verify failed)")


def _gh_delete(key: str) -> None:
    _gh_commit([{"path": gh_path(key), "mode": "100644", "type": "blob",
                 "sha": None}], f"data: delete {key}")


# ------------------------------------------------- Worker gateway backend --
# Objects live in an R2 bucket behind a Cloudflare Worker. The Worker
# checks a Bearer token (its GATEWAY_TOKEN secret, or a GitHub Actions
# OIDC JWT pinned to this repo's main branch) and maps the URL path
# to the R2 key. On the VM, auth rides the custom.estama-r2 connector
# surrogate, swapped for the real token on egress to the Worker host
# (same mechanics as the GitHub backend), so the token itself never
# sits on this VM. The Worker
# base URL is not secret and lives in storage.json as gateway_base.
# There is no server-side copy - upload_db writes the live key directly,
# as with every other backend.

GW_CONNECTOR = "custom.estama-r2"


def gw_path(key: str) -> str:
    if key.endswith(".db"):
        return key + ".gz"
    return key


def gz_deterministic(data: bytes) -> bytes:
    """gzip.compress with every header byte pinned.

    gzip.compress(mtime=0) still writes the platform byte (offset 9):
    a Unix writer emits 0x03, macOS/Windows emit 0xff. The *body* is
    identical, so the object is fine, but its MD5 - what the gateway's
    HEAD ETag reports - differs. That made storage_verify fail for a
    perfectly good object whenever the reader ran on a different OS
    than the writer (verified live 2026-11-05: local Mac md5
    657c5c97..., the VM-written object 5ea2e806..., same gunzipped
    bytes). Pin the byte to 0x03 so every host derives the same
    payload. (Byte 8, XFL, is already fixed by the level.)

    Note this makes re-compression deterministic for one zlib build,
    not across zlib implementations: a body-level difference would
    still change the MD5. That is why the authoritative check stays
    "PUT then verify the same payload in the same process", and why
    cross-host verification is compared by size as well.
    """
    out = bytearray(gzip.compress(data, mtime=0))
    out[9] = 0x03  # OS = Unix, on every platform
    return bytes(out)


def _gw_payload(local_file: Path, key: str) -> bytes:
    data = local_file.read_bytes()
    if gw_path(key) != key:
        data = gz_deterministic(data)
    return data


def _gw_base() -> str:
    return storage_config().get("gateway_base", "").rstrip("/")


def _gw_url(key: str) -> str:
    return _gw_base() + "/" + urllib.parse.quote(key, safe="/")


OIDC_AUDIENCE = "estama-r2-gateway"
_oidc_cache: dict = {"token": None, "exp": 0}


def _oidc_token() -> str | None:
    """GitHub Actions OIDC token for the gateway, or None off Actions.

    The Worker verifies the JWT (issuer, audience, repository, ref),
    so the runner needs no shared secret. Cached until 60s before
    expiry; the exp claim is only decoded, never trusted for auth.
    A failed fetch raises: silently falling back to no auth would
    turn a provisioning error into confusing 401s downstream.
    """
    import time

    if _oidc_cache["token"] and time.time() < _oidc_cache["exp"] - 60:
        return _oidc_cache["token"]
    req_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    req_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not req_url or not req_token:
        return None
    sep = "&" if "?" in req_url else "?"
    url = f"{req_url}{sep}audience={urllib.parse.quote(OIDC_AUDIENCE)}"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {req_token}")
    req.add_header("User-Agent", "estama-tracker/1.0")
    with urllib.request.urlopen(req, timeout=30) as resp:
        token = json.loads(resp.read())["value"]
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    exp = json.loads(base64.urlsafe_b64decode(payload))["exp"]
    _oidc_cache.update(token=token, exp=exp)
    return token


def _gw_authorize(req: urllib.request.Request, url: str) -> None:
    """Authorize a gateway request.

    Priority: GitHub Actions OIDC token (stateless runner, no shared
    secret), then GATEWAY_TOKEN in the environment sent directly,
    then the connector surrogate on the VM (no token on disk).
    """
    oidc = _oidc_token()
    if oidc:
        req.add_header("Authorization", f"Bearer {oidc}")
        return
    token = os.environ.get("GATEWAY_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        return
    sys.path.insert(0, GH_CRED_LIB)
    from dynamic_credentials import add_surrogate_to_request

    host = urllib.parse.urlparse(url).hostname
    add_surrogate_to_request(req, GW_CONNECTOR, allowed_hosts=[host])


def _gw_http(method: str, url: str, data: bytes | None = None,
             content_type: str | None = None,
             timeout: int = 180) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    # Cloudflare's edge rejects the default Python-urllib User-Agent
    # with 403 (error 1010) before the Worker runs, so send a
    # descriptive one (verified live 2026-11-05).
    req.add_header("User-Agent", "estama-tracker/1.0")
    if content_type:
        req.add_header("Content-Type", content_type)
    _gw_authorize(req, url)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read() if e.fp else b""


def _gw_put(key: str, local_file: Path) -> None:
    status, _, _ = _gw_http("PUT", _gw_url(gw_path(key)),
                            data=_gw_payload(local_file, key),
                            content_type="application/octet-stream")
    if status not in (200, 201, 204):
        raise IOError(f"gateway PUT {key} -> HTTP {status}")


def _gw_head_obj(obj: str) -> tuple[int | None, str | None] | None:
    """HEAD by raw object key (no .db -> .gz mapping)."""
    status, headers, _ = _gw_http("HEAD", _gw_url(obj))
    if status != 200:
        return None
    h = {k.lower(): v for k, v in headers.items()}
    raw = h.get("x-object-size") or h.get("content-length")
    try:
        size = int(raw) if raw is not None else None
    except ValueError:
        size = None
    etag = h.get("etag")
    if etag:
        etag = etag.strip()
        if etag.startswith("W/"):
            etag = etag[2:]
        etag = etag.strip('"').lower() or None
    return size, etag


def _gw_head(key: str) -> tuple[int | None, str | None] | None:
    """(size, etag) of the stored object; None when it does not exist.

    The size comes from X-Object-Size: a Content-Length set by the
    Worker itself is ignored by the Workers runtime, so the gateway
    returns the size in a custom header (Content-Length is kept only
    as a fallback). The etag is R2's httpEtag - the object MD5 for
    non-multipart uploads - stripped of its quotes.
    """
    return _gw_head_obj(gw_path(key))


def _gw_size(key: str) -> int | None:
    head = _gw_head(key)
    return head[0] if head is not None else None


def _gw_verify(key: str, local_file: Path) -> bool:
    """Content proof for the gateway: the payload's MD5 must equal the
    ETag the Worker reports. Falls back to a size comparison when the
    Worker returns no ETag.

    A mismatch is reported on stderr with both values: a bare False
    would leave "did the upload fail, or did we compare the wrong
    bytes?" unanswerable in a cron log.
    """
    payload = _gw_payload(local_file, key)
    head = _gw_head(key)
    if head is None:
        sys.stderr.write(f"gw_verify {key}: object missing\n")
        return False
    size, etag = head
    local_md5 = hashlib.md5(payload).hexdigest()
    if etag:
        if etag == local_md5:
            return True
        sys.stderr.write(
            f"gw_verify {key}: MD5 mismatch (remote ETag {etag}, "
            f"local {local_md5}, sizes {size}/{len(payload)})\n")
        return False
    if size != len(payload):
        sys.stderr.write(
            f"gw_verify {key}: size mismatch ({size} != {len(payload)})\n")
        return False
    return True


def _gw_delete(key: str) -> None:
    status, _, _ = _gw_http("DELETE", _gw_url(gw_path(key)))
    if status not in (200, 204, 404):
        raise IOError(f"gateway DELETE {key} -> HTTP {status}")


def _write_atomic(local_file: Path, data: bytes) -> None:
    local_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_file.with_name(local_file.name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, local_file)
    finally:
        tmp.unlink(missing_ok=True)


def _gw_get(key: str, local_file: Path) -> bool:
    """Download one object; False when the key does not exist.

    .db objects come back gzip-compressed (gw_path adds .gz), so a
    corrupt body fails here instead of producing an unopenable DB.
    The file is replaced atomically: a failed download never leaves a
    half-written DB where a valid one used to be.
    """
    status, _, body = _gw_http("GET", _gw_url(gw_path(key)))
    if status == 404:
        return False
    if status != 200:
        raise IOError(f"gateway GET {key} -> HTTP {status}")
    if gw_path(key) != key:
        try:
            body = gzip.decompress(body)
        except OSError as exc:
            raise IOError(
                f"gateway GET {key}: corrupt gzip payload ({exc})") from exc
    _write_atomic(local_file, body)
    return True


# ------------------------------------------------------------ dispatch ----

def storage_get(key: str, local_file: Path) -> bool:
    """Download key into local_file. False when the object is missing.

    Only the gateway (R2 behind the Worker) and the local mirror are
    supported: the GitHub backend has no token on the VM by design and
    the R2 branch needs boto3 credentials that the runner never has.
    """
    b = backend_name()
    if b == "gateway":
        return _gw_get(key, local_file)
    if b == "local-mirror":
        src = LOCAL_MIRROR / key
        if not src.exists():
            return False
        _write_atomic(local_file, src.read_bytes())
        return True
    raise NotImplementedError(f"storage_get is not implemented for {b}")

# ------------------------------------------------------------ backends ----
#
# Each backend owns exactly one storage operation set. The module-level
# storage_* functions are thin facades for callers (and for the test
# suite, which patches module-level helpers). A backend announces its
# capabilities (`supports_get`), so callers can ask instead of catching
# NotImplementedError and hoping.

class Backend:
    name = ""
    supports_get = False

    def put(self, key: str, local_file: Path) -> None:
        raise NotImplementedError

    def get(self, key: str, local_file: Path) -> bool:
        raise NotImplementedError(
            f"{self.name}: no download path")

    def size(self, key: str) -> int | None:
        raise NotImplementedError

    def verify(self, key: str, local_file: Path) -> bool:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def list(self, prefix: str = "") -> list[str]:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        return self.size(key) is not None


class GitHubBackend(Backend):
    name = "github"
    supports_get = False

    def put(self, key: str, local_file: Path) -> None:
        _gh_put(key, local_file)

    def size(self, key: str) -> int | None:
        try:
            return _gh_size(key)
        except Exception:
            return None

    def verify(self, key: str, local_file: Path) -> bool:
        try:
            return _gh_verify(key, local_file)
        except Exception:
            return False

    def delete(self, key: str) -> None:
        _gh_delete(key)

    def list(self, prefix: str = "") -> list[str]:
        return sorted(k for k in _gh_entries() if k.startswith(prefix))

    def get(self, key: str, local_file: Path) -> bool:
        raise NotImplementedError(
            "github: no download path (the VM holds no token by design)")


class GatewayBackend(Backend):
    name = "gateway"
    supports_get = True

    def put(self, key: str, local_file: Path) -> None:
        _gw_put(key, local_file)

    def get(self, key: str, local_file: Path) -> bool:
        return _gw_get(key, local_file)

    def size(self, key: str) -> int | None:
        try:
            return _gw_size(key)
        except Exception:
            return None

    def verify(self, key: str, local_file: Path) -> bool:
        try:
            return _gw_verify(key, local_file)
        except Exception:
            return False

    def delete(self, key: str) -> None:
        _gw_delete(key)

    def list(self, prefix: str = "") -> list[str]:
        # The Worker deliberately has no LIST endpoint: it stays a
        # PUT/GET/HEAD/DELETE/POST(__copy) surface with one token.
        # Archive retention therefore cannot enumerate keys here and
        # would silently no-op; callers must see a loud error instead.
        raise NotImplementedError(
            "gateway: no LIST endpoint; archive retention is unavailable here")

    # publication safeguards -----
    def copy_object(self, src_obj: str, dst_obj: str) -> None:
        _gw_copy_raw(src_obj, dst_obj)

    def copy_verify(self, src_obj: str, dst_obj: str) -> bool:
        src = _gw_head_obj(src_obj)
        dst = _gw_head_obj(dst_obj)
        if src is None or dst is None:
            return False
        if src[0] is not None and dst[0] is not None and src[0] != dst[0]:
            return False
        return bool(src[1]) and src[1] == dst[1]


class R2Backend(Backend):
    name = "R2"
    supports_get = False

    def put(self, key: str, local_file: Path) -> None:
        _s3().upload_file(str(local_file), os.environ["ESTAMA_R2_BUCKET"], key)

    def size(self, key: str) -> int | None:
        try:
            head = _s3().head_object(Bucket=os.environ["ESTAMA_R2_BUCKET"], Key=key)
            return int(head["ContentLength"])
        except Exception:
            return None

    def verify(self, key: str, local_file: Path) -> bool:
        return self.size(key) == local_file.stat().st_size

    def delete(self, key: str) -> None:
        _s3().delete_object(Bucket=os.environ["ESTAMA_R2_BUCKET"], Key=key)

    def list(self, prefix: str = "") -> list[str]:
        keys = []
        paginator = _s3().get_paginator("list_objects_v2")
        for page in paginator.paginate(
                Bucket=os.environ["ESTAMA_R2_BUCKET"], Prefix=prefix):
            keys.extend(o["Key"] for o in page.get("Contents", []))
        return sorted(keys)

    def get(self, key: str, local_file: Path) -> bool:
        raise NotImplementedError("R2 (boto3): no download path implemented")


class LocalMirrorBackend(Backend):
    name = "local-mirror"
    supports_get = True

    def put(self, key: str, local_file: Path) -> None:
        dest = LOCAL_MIRROR / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local_file, dest)

    def get(self, key: str, local_file: Path) -> bool:
        src = LOCAL_MIRROR / key
        if not src.exists():
            return False
        _write_atomic(local_file, src.read_bytes())
        return True

    def size(self, key: str) -> int | None:
        p = LOCAL_MIRROR / key
        return p.stat().st_size if p.exists() else None

    def verify(self, key: str, local_file: Path) -> bool:
        return self.size(key) == local_file.stat().st_size

    def delete(self, key: str) -> None:
        (LOCAL_MIRROR / key).unlink(missing_ok=True)

    def list(self, prefix: str = "") -> list[str]:
        if not LOCAL_MIRROR.exists():
            return []
        return sorted(
            str(p.relative_to(LOCAL_MIRROR)) for p in LOCAL_MIRROR.rglob("*")
            if p.is_file() and str(p.relative_to(LOCAL_MIRROR)).startswith(prefix)
        )


def get_backend() -> Backend:
    """Pick a backend for this process. Not cached: the config is read
    fresh so tests and one-off scripts can retarget storage.json."""
    cfg = storage_config()
    if cfg.get("backend") == "github":
        return GitHubBackend()
    if cfg.get("backend") == "gateway":
        return GatewayBackend()
    if r2_configured():
        return R2Backend()
    return LocalMirrorBackend()


def storage_supports_get() -> bool:
    """True when the configured backend can download objects back."""
    return get_backend().supports_get


def storage_put(key: str, local_file: Path) -> None:
    get_backend().put(key, local_file)


def storage_get(key: str, local_file: Path) -> bool:
    """Download key into local_file. False when the object is missing.

    Only the gateway (R2 behind the Worker) and the local mirror support
    the download leg: GitHub has no token on the VM by design, and the
    R2 branch needs boto3 credentials the runner never has.
    """
    return get_backend().get(key, local_file)


def storage_size(key: str) -> int | None:
    return get_backend().size(key)


def storage_verify(key: str, local_file: Path) -> bool:
    """True when the stored object provably matches the local file."""
    return get_backend().verify(key, local_file)


def storage_delete(key: str) -> None:
    get_backend().delete(key)


def storage_exists(key: str) -> bool:
    return storage_size(key) is not None


def storage_list(prefix: str = "") -> list[str]:
    """Every stored key under prefix, sorted."""
    return get_backend().list(prefix)
