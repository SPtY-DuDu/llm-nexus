"""CLI entry point for LLM Nexus."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Optional

from . import __version__
from .config import Config


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="llm-nexus",
        description="⚡ The universal LLM gateway — multi-key rotation, circuit "
                    "breaking, protocol translation, live dashboard. Zero dependencies.",
    )
    p.add_argument("-v", "--version", action="version", version=f"llm-nexus {__version__}")
    sub = p.add_subparsers(dest="command")

    run = sub.add_parser("run", help="start the gateway server")
    run.add_argument("-c", "--config", help="path to config JSON")
    run.add_argument("--host", help="override listen host")
    run.add_argument("--port", type=int, help="override listen port")
    run.add_argument("--env", action="store_true", help="read config from NEXUS_* env vars")
    run.add_argument("--log-level", default="INFO")

    init = sub.add_parser("init", help="print a starter config JSON")
    init.add_argument("-o", "--output", help="write to file instead of stdout")
    init.add_argument("--example", action="store_true", help="include example upstreams")

    check = sub.add_parser("check", help="validate a config file and show summary")
    check.add_argument("-c", "--config", required=True)

    doc = sub.add_parser("doctor",
                         help="probe every upstream and API key for health")
    doc.add_argument("-c", "--config", help="path to config JSON")
    doc.add_argument("--env", action="store_true", help="read config from NEXUS_* env vars")
    doc.add_argument("--quota", action="store_true",
                     help="also attempt a best-effort billing/quota read")
    doc.add_argument("--chat", action="store_true",
                     help="send one real minimal completion per key "
                          "(the only way to catch an exhausted-balance key)")
    doc.add_argument("--model", help="model to use for --chat probing")
    doc.add_argument("--timeout", type=float, default=15.0,
                     help="per-probe timeout in seconds (default 15)")
    doc.add_argument("--json", action="store_true", help="emit JSON instead of text")
    doc.add_argument("--no-color", action="store_true", help="disable ANSI colors")

    sub.add_parser("status-help", help="show how to query live status")

    return p


def _load_config(args: argparse.Namespace) -> Config:
    if getattr(args, "env", False):
        return Config.from_env()
    if getattr(args, "config", None):
        return Config.from_file(args.config)
    return Config()


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd is None:
        parser.print_help()
        return 0

    if cmd == "init":
        from .config import Upstream
        cfg = Config()
        if args.example:
            cfg.upstreams = [
                Upstream("primary", "https://api.openai.com/v1",
                         ["sk-YOUR_KEY_1", "sk-YOUR_KEY_2"],
                         protocol="openai", rotation="round_robin", models=["*"]),
                Upstream("claude", "https://api.anthropic.com",
                         ["sk-ant-YOUR_KEY"], protocol="anthropic",
                         rotation="least_latency", models=["claude-*"]),
            ]
        text = cfg.to_json()
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
            print(f"wrote {args.output}")
        else:
            print(text)
        return 0

    if cmd == "check":
        try:
            cfg = Config.from_file(args.config)
            cfg.validate()
        except Exception as e:
            print(f"INVALID: {e}", file=sys.stderr)
            return 1
        print(f"VALID: {len(cfg.upstreams)} upstream(s), "
              f"{sum(len(u.api_keys) for u in cfg.upstreams)} key(s)")
        for u in cfg.upstreams:
            print(f"  • {u.name}: {u.protocol} @ {u.base_url} "
                  f"({len(u.api_keys)} keys, rotation={u.rotation})")
        return 0

    if cmd == "doctor":
        from .doctor import run_doctor, format_report
        try:
            cfg = _load_config(args)
            cfg.validate()
        except Exception as e:
            print(f"config error: {e}", file=sys.stderr)
            return 1
        report = run_doctor(cfg, check_quota=args.quota, timeout=args.timeout,
                            chat_probe=args.chat, model=args.model)
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(format_report(report, color=not args.no_color))
        # Exit non-zero when any key is definitively broken, so CI can gate on it.
        return 2 if report.count("fail") else 0

    if cmd == "status-help":
        print("Once the gateway is running:")
        print("  curl http://127.0.0.1:8080/healthz        # health")
        print("  curl http://127.0.0.1:8080/status         # full JSON status")
        print("  open http://127.0.0.1:8080/dashboard     # live dashboard")
        return 0

    if cmd == "run":
        logging.basicConfig(
            level=getattr(logging, args.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        )
        try:
            cfg = _load_config(args)
            cfg.validate()
        except Exception as e:
            print(f"config error: {e}", file=sys.stderr)
            return 1
        from .server import serve
        serve(cfg, host=args.host, port=args.port)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
