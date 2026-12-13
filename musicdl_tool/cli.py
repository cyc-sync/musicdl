from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .client import DEFAULT_BASE_URL, MusicDLClient
from .fake_lossless import (
    DEFAULT_BACKUP_DIR,
    DEFAULT_CSV,
    DEFAULT_MUSIC_DIR,
    _find_best_with_engine,
    execute_replacements,
    plan_replacements,
)
from .lossless_check import check_lossless, compare_audio_content
from .pymusicdl_client import PyMusicDLClient
from .tags import apply_tag_plan, scan_library

console = Console()


def _parse_sources(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [s.strip() for s in raw.split(",") if s.strip()]


def cmd_status(args: argparse.Namespace) -> int:
    client = MusicDLClient(base_url=args.base_url)
    ok = client.health()
    if not ok and args.start:
        client.ensure_server()
        ok = client.health()
    print(json.dumps({"base_url": client.base_url, "healthy": ok}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_search(args: argparse.Namespace) -> int:
    srcs = _parse_sources(args.sources)
    if args.engine == "go":
        items = MusicDLClient(base_url=args.base_url).search(args.query, sources=srcs, exact_artist=args.exact_artist)
    elif args.engine == "pymusicdl":
        items = PyMusicDLClient().search(args.query, sources=srcs)
    else:
        items = PyMusicDLClient().search(args.query, sources=srcs) + MusicDLClient(base_url=args.base_url).search(
            args.query, sources=srcs, exact_artist=args.exact_artist
        )
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    table = Table(title=f"Search ({args.engine}): {args.query} ({len(items)} hits)")
    table.add_column("#", justify="right")
    table.add_column("Source")
    table.add_column("Name")
    table.add_column("Artist")
    table.add_column("Album")
    table.add_column("Ext")
    table.add_column("Size")
    table.add_column("Dur(s)", justify="right")
    for idx, x in enumerate(items[: args.limit], 1):
        table.add_row(
            str(idx),
            x["source"],
            x["name"],
            x["artist"],
            x.get("album", ""),
            x.get("ext", ""),
            str(x.get("file_size", "")),
            str(x.get("duration", "")),
        )
    console.print(table)
    return 0


def cmd_best(args: argparse.Namespace) -> int:
    res = _find_best_with_engine(
        engine=args.engine,
        query=args.query,
        title=args.title,
        artist=args.artist,
        expected_duration=args.duration,
        sources=_parse_sources(args.sources),
        base_url=args.base_url,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    best = res.get("best")
    if not best:
        console.print(f"[red]No playable source found[/red] (engine={args.engine}, checked={res.get('checked_count', 0)})")
        return 1
    ins = best.get("inspect") or {}
    console.print(
        f"[green]Best ({best.get('engine', args.engine)}):[/green] [{best['source']}] {best['artist']} - {best['name']} "
        f"| album={best.get('album') or '-'} | dur={best.get('duration')}s "
        f"| bitrate={ins.get('bitrate') or best.get('bitrate') or '-'} | size={ins.get('size') or best.get('file_size') or '-'} "
        f"| ext={best.get('ext') or '-'} | preview={best.get('preview_only')} "
        f"| tier={best.get('quality_tier')} | match={best.get('match_score'):.1f}"
    )
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    res = _find_best_with_engine(
        engine=args.engine,
        query=args.query,
        title=args.title,
        artist=args.artist,
        expected_duration=args.duration,
        sources=_parse_sources(args.sources),
        base_url=args.base_url,
    )
    best = res.get("best")
    if not best:
        console.print("[red]No playable source found to download.[/red]")
        return 1
    if best.get("engine") == "pymusicdl" or best.get("download_url"):
        path = PyMusicDLClient().download(best, dest_dir=args.dest, filename=args.filename)
    else:
        path = MusicDLClient(base_url=args.base_url).download(
            best, dest_dir=args.dest, filename=args.filename, embed=not args.no_embed
        )
    ins = best.get("inspect") or {}
    console.print(
        f"[green]Downloaded ({best.get('engine', args.engine)}):[/green] {path}\n"
        f"  source={best['source']} bitrate={ins.get('bitrate') or best.get('bitrate')} "
        f"size={ins.get('size') or best.get('file_size')} preview={best.get('preview_only')}"
    )
    if not args.no_check:
        chk = check_lossless(path)
        color = "green" if chk["verdict"] == "likely_lossless" else "yellow"
        console.print(f"  [{color}]Lossless check:[/{color}] {chk['verdict']} — {chk['reason']}")
    return 0


def cmd_check_lossless(args: argparse.Namespace) -> int:
    chk = check_lossless(args.path, window_s=args.window)
    if args.json:
        print(json.dumps(chk, ensure_ascii=False, indent=2))
        return 0
    color = "green" if chk["verdict"] == "likely_lossless" else "yellow"
    console.print(
        f"[{color}]{chk['verdict']}[/{color}] | {chk['file']} | "
        f"{chk['sample_rate']}Hz/{chk['bits_per_sample'] or '?'}bit | "
        f"{chk['size_mb']} MB | cutoff={chk['cutoff_hz']}Hz | drop={chk['drop_db']}dB\n"
        f"  {chk['reason']}"
    )
    return 0


def cmd_compare_audio(args: argparse.Namespace) -> int:
    res = compare_audio_content(
        args.path_a,
        args.path_b,
        min_similarity=args.min_similarity,
        max_duration_diff_s=args.max_duration_diff,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["same_content"] else 1
    color = "green" if res["same_content"] else "red"
    console.print(
        f"[{color}]{'SAME' if res['same_content'] else 'DIFFERENT'}[/{color}] | "
        f"sim={res['similarity']:.4f} | lag={res['best_lag_s']}s | "
        f"dur={res['duration_a']}s vs {res['duration_b']}s (diff={res['duration_diff_s']}s) | "
        f"{res['reason']}"
    )
    return 0 if res["same_content"] else 1


def cmd_scan_tags(args: argparse.Namespace) -> int:
    manifest = scan_library(args.dir, args.out)
    if args.json:
        print(json.dumps({k: v for k, v in manifest.items() if k != "tracks"}, ensure_ascii=False, indent=2))
        return 0
    console.print(
        f"[green]Scanned:[/green] {manifest['total_tracks']} tracks "
        f"({manifest['flagged_tracks']} flagged) -> {args.out}"
    )
    console.print(f"Extensions: {manifest['ext_counts']}")
    table = Table(title="Tag Issues Summary")
    table.add_column("Issue")
    table.add_column("Count", justify="right")
    for k, v in manifest["issue_counts"].items():
        table.add_row(k, str(v))
    console.print(table)
    return 0


def cmd_apply_tags(args: argparse.Namespace) -> int:
    res = apply_tag_plan(args.plan, args.dir, dry_run=not args.apply)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["error_count"] == 0 else 1


def cmd_enrich_scan(args: argparse.Namespace) -> int:
    from .enrich import fetch_candidates_for_library

    res = fetch_candidates_for_library(args.dir, args.out, max_workers=args.workers)
    summary = {k: v for k, v in res.items() if k != "items"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_enrich_apply(args: argparse.Namespace) -> int:
    from .enrich import apply_enrich_plan

    res = apply_enrich_plan(args.plan, args.dir, dry_run=not args.apply, min_confidence=args.min_confidence)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["error_count"] == 0 else 1


def cmd_plan_replace(args: argparse.Namespace) -> int:
    grades = tuple(g.strip().upper() for g in args.grades.split(",") if g.strip())
    plan = plan_replacements(
        csv_path=args.csv,
        music_dir=args.dir,
        out_path=args.out,
        grades=grades,
        sources=_parse_sources(args.sources),
        limit=args.limit,
        engine=args.engine,
        base_url=args.base_url,
    )
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    table = Table(title=f"Fake Lossless Replacement Plan ({plan['found_count']}/{plan['total_flagged']} matched)")
    table.add_column("Grade")
    table.add_column("File")
    table.add_column("Best Source")
    table.add_column("Bitrate")
    table.add_column("Size")
    table.add_column("Tier")
    for e in plan["entries"]:
        b = e.get("best")
        ins = (b or {}).get("inspect") or {}
        table.add_row(
            e["verdict"][:1],
            e["file"][:45],
            b["source"] if b else "-",
            str(ins.get("bitrate") or "-") if b else "-",
            str(ins.get("size") or "-") if b else "-",
            str(b.get("quality_tier")) if b else "-",
        )
    console.print(table)
    if args.out:
        console.print(f"Plan saved to: {args.out}")
    return 0


def cmd_replace(args: argparse.Namespace) -> int:
    res = execute_replacements(
        plan_path=args.plan,
        music_dir=args.dir,
        backup_dir=args.backup_dir,
        dry_run=not args.apply,
        only_approved=not args.all,
        min_quality_tier=args.min_tier,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="musicdl-tool", description="Local music library & best-source downloader")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="go-music-dl base URL (default: %(default)s)")
    p.add_argument(
        "--engine",
        choices=("pymusicdl", "go", "both"),
        default="pymusicdl",
        help="Search/download backend (default: pymusicdl)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="Check go-music-dl server health")
    sp.add_argument("--start", action="store_true", help="Start server if not running")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("search", help="Search songs across sources")
    sp.add_argument("query")
    sp.add_argument("--sources", help="Comma-separated source list")
    sp.add_argument("--exact-artist", action="store_true")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("best", help="Find the best playable audio source")
    sp.add_argument("query")
    sp.add_argument("--title")
    sp.add_argument("--artist")
    sp.add_argument("--duration", type=float)
    sp.add_argument("--sources")
    sp.add_argument("--max-inspect", type=int, default=12)
    sp.add_argument("--allow-preview", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_best)

    sp = sub.add_parser("download", help="Find best source and download to directory")
    sp.add_argument("query")
    sp.add_argument("--dest", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--filename", help="Optional output base filename (without ext)")
    sp.add_argument("--title")
    sp.add_argument("--artist")
    sp.add_argument("--duration", type=float)
    sp.add_argument("--sources")
    sp.add_argument("--max-inspect", type=int, default=12)
    sp.add_argument("--allow-preview", action="store_true")
    sp.add_argument("--no-embed", action="store_true")
    sp.add_argument("--no-check", action="store_true", help="Skip automatic lossless spectrum check")
    sp.set_defaults(func=cmd_download)

    sp = sub.add_parser("check-lossless", help="Run spectrum check on an audio file to verify true lossless")
    sp.add_argument("path")
    sp.add_argument("--window", type=float, default=8.0, help="Window length in seconds per sample point")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_check_lossless)

    sp = sub.add_parser("compare-audio", help="Compare duration and audio content similarity of two files")
    sp.add_argument("path_a")
    sp.add_argument("path_b")
    sp.add_argument("--min-similarity", type=float, default=0.75)
    sp.add_argument("--max-duration-diff", type=float, default=6.0)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_compare_audio)

    sp = sub.add_parser("scan-tags", help="Scan audio metadata tags in local music folder")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--out", default="/Users/cycle/Agents/musicdl/data/tags_manifest.json")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_scan_tags)

    sp = sub.add_parser("apply-tags", help="Apply a tag-update JSON plan (dry-run by default)")
    sp.add_argument("plan")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--apply", action="store_true", help="Actually write tags (backs up originals first)")
    sp.set_defaults(func=cmd_apply_tags)

    sp = sub.add_parser("enrich-scan", help="Fetch online album & cover-art candidates for tracks missing metadata")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--out", default="/Users/cycle/Agents/musicdl/data/enrich_candidates.json")
    sp.add_argument("--workers", type=int, default=4)
    sp.set_defaults(func=cmd_enrich_scan)

    sp = sub.add_parser("enrich-apply", help="Apply an album & cover-art enrichment plan (dry-run by default)")
    sp.add_argument("plan")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--min-confidence", choices=("high", "medium", "low"), default="medium")
    sp.add_argument("--apply", action="store_true", help="Actually write albums and embed covers (backs up tags first)")
    sp.set_defaults(func=cmd_enrich_apply)

    sp = sub.add_parser("plan-replace", help="Plan replacements for flagged fake-lossless files")
    sp.add_argument("--csv", default=str(DEFAULT_CSV))
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--out", default="/Users/cycle/Agents/musicdl/data/replace_plan.json")
    sp.add_argument("--grades", default="A,B,C")
    sp.add_argument("--sources")
    sp.add_argument("--limit", type=int)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_plan_replace)

    sp = sub.add_parser("replace", help="Execute approved replacements (dry-run by default)")
    sp.add_argument("plan")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR))
    sp.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    sp.add_argument("--min-tier", type=int, default=3, help="3=lossless, 2=320k, 1=medium, 0=any")
    sp.add_argument("--all", action="store_true", help="Process even entries without approved=true")
    sp.add_argument("--apply", action="store_true")
    sp.set_defaults(func=cmd_replace)

    sp = sub.add_parser("web", help="Launch local MusicDL Studio Web UI integrated with foobar2000")
    sp.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s)")
    sp.add_argument("--port", type=int, default=18765, help="Bind port (default: %(default)s)")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR), help="Music library directory")
    sp.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    sp.set_defaults(func=cmd_web)

    sp = sub.add_parser("desktop", help="Launch MusicDL Studio as a native macOS desktop app")
    sp.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s)")
    sp.add_argument("--port", type=int, default=18765, help="Bind port (default: %(default)s)")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR), help="Music library directory")
    sp.set_defaults(func=cmd_desktop)

    sp = sub.add_parser("watch-foobar", help="Watch foobar2000 and auto-start/stop MusicDL Studio")
    sp.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s)")
    sp.add_argument("--port", type=int, default=18765, help="Bind port (default: %(default)s)")
    sp.add_argument("--dir", default=str(DEFAULT_MUSIC_DIR), help="Music library directory")
    sp.add_argument("--interval", type=float, default=2.0, help="Poll interval in seconds (default: %(default)s)")
    sp.add_argument("--open-browser", action="store_true", help="Open browser automatically when foobar2000 launches")
    sp.set_defaults(func=cmd_watch_foobar)

    return p


def cmd_web(args: argparse.Namespace) -> int:
    from .web import run_web_server

    return run_web_server(
        host=args.host,
        port=args.port,
        music_dir=args.dir,
        open_browser=not args.no_open,
    )


def cmd_desktop(args: argparse.Namespace) -> int:
    from .desktop import run_desktop_app

    return run_desktop_app(
        host=args.host,
        port=args.port,
        music_dir=args.dir,
    )


def cmd_watch_foobar(args: argparse.Namespace) -> int:
    from .watcher import watch_foobar

    return watch_foobar(
        host=args.host,
        port=args.port,
        music_dir=args.dir,
        interval=args.interval,
        open_browser=args.open_browser,
    )


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
