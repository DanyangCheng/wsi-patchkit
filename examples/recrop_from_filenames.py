"""Generate, or sequentially submit, native-level crops to an existing server.

Run with .venv/bin/python examples/recrop_from_filenames.py --help.
The default only writes a JSON plan and does not contact the server.
"""

import argparse
import getpass
import http.cookiejar
import json
import math
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener


NAME = re.compile(
    r"(?P<slide>.+)_x(?P<x>\d+)_y(?P<y>\d+)_w(?P<width>\d+)_h(?P<height>\d+)"
    r"_(?P<token>[A-Za-z0-9]+)\.(?:png|jpe?g)$", re.IGNORECASE
)


def make_plan(names, scale, level, image_format):
    plan = []
    seen = set()
    for name in names:
        filename = name.strip().replace("\\", "/").rsplit("/", 1)[-1]
        if not filename or filename in seen:
            continue
        seen.add(filename)
        match = NAME.fullmatch(filename)
        if not match:
            raise ValueError(f"Cannot parse crop filename: {filename}")
        fields = match.groupdict()
        region = {key: int(fields[key]) * scale for key in ("x", "y", "width", "height")}
        if min(region["width"], region["height"]) < 1:
            raise ValueError(f"Empty crop: {filename}")
        slide = fields["slide"]
        output = (
            f"{slide}_x{region['x']}_y{region['y']}_w{region['width']}_h{region['height']}"
            f"_{fields['token']}L{level}.{image_format}"
        )
        if len(output) > 200:
            raise ValueError(f"Output filename exceeds server limit: {output}")
        plan.append({
            "source_filename": filename,
            "slide_id": slide,
            "endpoint": f"/api/slides/{quote(slide, safe='')}/crops",
            "payload": {**region, "level": level, "format": image_format, "filename": output},
        })
    if not plan:
        raise ValueError("No crop filenames found")
    return plan


class Client:
    def __init__(self, url):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("--url must be an HTTP(S) server URL")
        self.url = url.rstrip("/")
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = None

    def request(self, path, payload=None):
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers.update({"Content-Type": "application/json", "Origin": self.origin})
            if self.csrf:
                headers["X-CSRF-Token"] = self.csrf
        try:
            with self.opener.open(Request(self.url + path, data=data, headers=headers), timeout=120) as response:
                return json.load(response)
        except HTTPError as error:
            detail = error.read().decode(errors="replace")[:1000]
            raise RuntimeError(f"HTTP {error.code} {path}: {detail}") from error


def validate_metadata(item, metadata, source_level, target_level, scale):
    levels = {entry["level"]: entry for entry in metadata["levels"]}
    source, target = levels[source_level], levels[target_level]
    ratios = [a / b for a, b in zip(source["downsample"], target["downsample"], strict=True)]
    if not all(math.isclose(ratio, scale, rel_tol=1e-6) for ratio in ratios):
        raise ValueError(f"{item['slide_id']}: actual level ratios {ratios}, expected {scale}")
    p = item["payload"]
    if p["x"] + p["width"] > target["width"] or p["y"] + p["height"] > target["height"]:
        raise ValueError(f"Crop outside Level {target_level}: {item['source_filename']}")
    return target.get("mpp")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Crop directory (recursive), or UTF-8 text list, one filename per line")
    parser.add_argument("--url", help="Existing PatchKit server, e.g. http://192.168.0.129:8000")
    parser.add_argument("--source-level", type=int, default=3)
    parser.add_argument("--target-level", type=int, default=1)
    parser.add_argument("--scale", type=int, default=4)
    parser.add_argument("--format", choices=("png", "jpg"), default="png")
    parser.add_argument("--plan", type=Path, default=Path("recrop-plan.json"))
    parser.add_argument("--log", type=Path, default=Path("recrop-results.jsonl"))
    parser.add_argument("--username", help="Prompt securely for password if authentication is enabled")
    parser.add_argument("--execute", action="store_true", help="Submit crops; otherwise only generate the plan")
    parser.add_argument("--job-timeout", type=float, default=3600)
    args = parser.parse_args()
    if args.scale < 1 or min(args.source_level, args.target_level) < 0 or args.job_timeout <= 0:
        parser.error("Scale and timeout must be positive; levels must be non-negative")
    if args.execute and not args.url:
        parser.error("--execute requires --url")
    if args.input.is_dir():
        names = [p.name for p in sorted(args.input.rglob("*")) if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    else:
        names = args.input.read_text(encoding="utf-8-sig").splitlines()
    plan = make_plan(names, args.scale, args.target_level, args.format)
    args.plan.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Plan: {args.plan.resolve()} ({len(plan)} crops)")
    if not args.execute:
        print("No requests submitted. Review the plan, then add --execute --url SERVER.")
        return
    client = Client(args.url)
    if args.username:
        session = client.request("/api/auth/login", {"username": args.username, "password": getpass.getpass()})
        client.csrf = session.get("csrf_token")
    available = {slide["id"] for slide in client.request("/api/slides")}
    metadata = {}
    # Preflight the entire batch before writing any crops on the server.
    for item in plan:
        slide = item["slide_id"]
        if slide not in available:
            raise ValueError(f"Server has no exact slide ID {slide!r}; check /api/slides")
        if slide not in metadata:
            metadata[slide] = client.request(f"/api/slides/{quote(slide, safe='')}")
        validate_metadata(item, metadata[slide], args.source_level, args.target_level, args.scale)
    for slide, info in metadata.items():
        target = next(entry for entry in info["levels"] if entry["level"] == args.target_level)
        print(f"Validated {slide}: Level {args.target_level}, native MPP={target.get('mpp')}")
    with args.log.open("a", encoding="utf-8") as log:
        for index, item in enumerate(plan, 1):
            job = client.request(item["endpoint"], item["payload"])
            record = {"server": client.url, **item, "job": job}
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()
            deadline = time.monotonic() + args.job_timeout
            while job["status"] in ("queued", "running"):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Job {job['job_id']} still pending; inspect server before retrying")
                time.sleep(1)
                job = client.request(item["endpoint"] + "/" + quote(job["job_id"], safe=""))
            record["job"] = job
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()
            if job["status"] != "completed":
                raise RuntimeError(f"Crop failed: {job}")
            print(f"[{index}/{len(plan)}] completed: {job['filename']}")


if __name__ == "__main__":
    main()
