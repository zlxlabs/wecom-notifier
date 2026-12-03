"""Check that PyPI has published the exact distributions built by this workflow."""

import argparse
import hashlib
import json
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_PAYLOAD_BYTES = 2_000_000


def verify_release(
    version, directory, *, timeout=120, interval=10,
    urlopen=urlopen, sleep=sleep, monotonic=monotonic,
):
    filenames = (
        f"wecom_notifier-{version}-py3-none-any.whl",
        f"wecom_notifier-{version}.tar.gz",
    )
    expected = {}
    for filename in filenames:
        digest = hashlib.sha256((directory / filename).read_bytes()).hexdigest()
        expected[filename] = digest
        print(f"Built {filename} sha256={digest}", flush=True)

    request = Request(
        f"https://pypi.org/pypi/wecom-notifier/{version}/json",
        headers={"Accept": "application/json", "User-Agent": "wecom-notifier-release-check"},
    )
    deadline = monotonic() + timeout
    last_observation = "no request made"
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            with urlopen(request, timeout=min(20, remaining)) as response:
                if response.status != 200:
                    raise SystemExit(f"PyPI verification returned HTTP {response.status}")
                # urllib exposes the HTTPResponse socket via its buffered body stream.
                raw = getattr(getattr(response, "fp", None), "raw", None)
                sock = getattr(raw, "_sock", None)
                read_timeout = sock.gettimeout() if sock is not None else None
                read_chunk = getattr(response, "read1", response.read)
                payload = bytearray()
                while len(payload) <= MAX_PAYLOAD_BYTES:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("deadline reached while reading the response body")
                    if sock is not None and not response.isclosed():
                        sock.settimeout(min(read_timeout, remaining) if read_timeout is not None else remaining)
                    chunk = read_chunk(min(8192, MAX_PAYLOAD_BYTES + 1 - len(payload)))
                    if monotonic() >= deadline:
                        raise TimeoutError("deadline reached while reading the response body")
                    if not chunk:
                        break
                    payload.extend(chunk)
        except HTTPError as error:
            status = error.code
            error.close()
            last_observation = f"HTTP {status}"
            if status not in (404, 429) and not 500 <= status < 600:
                raise SystemExit(f"PyPI verification returned {last_observation}") from None
        except URLError as error:
            last_observation = f"URL error: {error.reason}"
        except TimeoutError as error:
            last_observation = f"TimeoutError: {error}"
        else:
            if len(payload) > MAX_PAYLOAD_BYTES:
                raise SystemExit(f"PyPI HTTP 200: release metadata exceeded {MAX_PAYLOAD_BYTES} bytes")
            try:
                release = json.loads(payload)
            except ValueError as error:
                raise SystemExit(f"PyPI HTTP 200: invalid release JSON ({error})") from None
            info = release.get("info") if isinstance(release, dict) else None
            if not isinstance(info, dict):
                raise SystemExit("PyPI HTTP 200: missing project or version metadata")
            name = info.get("name")
            if (
                not isinstance(name, str)
                or name.lower().replace("_", "-") != "wecom-notifier"
                or info.get("version") != version
            ):
                raise SystemExit("PyPI HTTP 200: unexpected project or version metadata")

            files = {
                item["filename"]: item.get("digests", {}).get("sha256")
                for item in release.get("urls", [])
            }
            for filename, digest in expected.items():
                if filename in files and files[filename] != digest:
                    raise SystemExit(f"PyPI HTTP 200: SHA256 mismatch for {filename}")
            extra = files.keys() - expected.keys()
            if extra:
                raise SystemExit(f"PyPI HTTP 200: unexpected files: {', '.join(sorted(extra))}")
            missing = expected.keys() - files.keys()
            if not missing:
                if monotonic() < deadline:
                    print(f"PyPI verified both distributions and SHA256 values for {version}")
                    return
                last_observation = "HTTP 200: both files matched after the deadline"
                break
            last_observation = f"HTTP 200: missing files: {', '.join(sorted(missing))}"

        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(interval, remaining))

    raise SystemExit(f"PyPI verification timed out after {timeout}s; last observation: {last_observation}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    verify_release(args.version, args.directory)
