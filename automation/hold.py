"""Flip one or all items in posts/<date>/publish.json between 'hold' and 'planned'."""
from __future__ import annotations

import argparse
import datetime as dt
import json

from automation.config import IST, POSTS_DIR
from automation.notify import send_notification
from automation.publish import validate_impactstory_only_doc


def main() -> None:
    parser = argparse.ArgumentParser(description="Hold or resume scheduled items in publish.json")
    parser.add_argument("--date", help="YYYY-MM-DD (default: tomorrow IST if after 17:00 else today IST)")
    parser.add_argument("--item", required=True, help="Item ID (e.g. p1, reel, story) or 'all'")
    parser.add_argument("--status", choices=["hold", "planned"], required=True)
    parser.add_argument("--reason", default="", help="Optional note recorded on the item")
    parser.add_argument(
        "--approve-consent",
        action="store_true",
        help="Confirm manual consent check for identifiable children when setting status=planned",
    )
    args = parser.parse_args()

    now = dt.datetime.now(IST)
    if args.date:
        target = dt.date.fromisoformat(args.date)
    else:
        target = now.date() + (dt.timedelta(days=1) if now.hour >= 17 else dt.timedelta(days=0))

    pub_file = POSTS_DIR / target.isoformat() / "publish.json"
    if not pub_file.exists():
        raise SystemExit(f"publish.json not found at {pub_file}")

    doc = json.loads(pub_file.read_text(encoding="utf-8"))
    validate_impactstory_only_doc(doc, str(pub_file))
    updated: list[str] = []
    for item in doc.get("items", []):
        if args.item == "all" or item.get("id") == args.item:
            if item.get("status") == "published":
                print(f"Skipping {item['id']}: already published.")
                continue
            if args.status == "planned" and item.get("consent_check_required") and not item.get("consent_approved"):
                if not args.approve_consent:
                    raise SystemExit(
                        f"Refusing to resume '{item['id']}': flagged for identifiable children consent check. "
                        "Re-run with --approve-consent after manually verifying consent."
                    )
                item["consent_approved"] = True
                item.pop("hold_reason", None)
            item["status"] = args.status
            if args.reason:
                item["hold_reason"] = args.reason
            updated.append(f"{item['id']} ({item['slot']}) -> {args.status}")

    if not updated:
        raise SystemExit(f"No matching unpublished item '{args.item}' found in {pub_file}")

    pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    send_notification(
        f"@theimpactstory schedule updated ({target.isoformat()})",
        updated + ([f"Reason: {args.reason}"] if args.reason else []),
    )


if __name__ == "__main__":
    main()
