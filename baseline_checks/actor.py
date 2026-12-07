"""A hosted correction attributes the real operator after restart.

Also routes the landing through the review-desk evidence path: the signed
evidence and the desk's independently kept archive still verify after a
restart (跨重启署名).
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proofdesk.environment import BOOK_ID, DeskEnvironment


def check():
    with TemporaryDirectory() as directory:
        desk = DeskEnvironment(Path(directory))
        desk.author_desk.issue_mandate(
            desk.station.person, station_id=desk.station.station_id,
            book_id=BOOK_ID, chapter_ids=["ch1"], mandate_id="desk-v1",
            line_id="desk", version=1, edit_self=True, redelegate=False,
        )
        desk.sync_station()
        desk.deliver_to_library()
        desk.terminal.request_hosted(
            book_id=BOOK_ID, chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "灯市如昼", "new": "灯市如旧"}],
            summary="Hosted attribution rehearsal", library_connected=True,
        )
        desk.sync_station()
        desk.deliver_to_library()
        revision, = desk.restart().library.revision_report()
        assert revision["mode"] == "hosted_station"
        assert revision["actual_operator"]["id"] == desk.terminal.person.id

        # The library's signed evidence reaches the external review desk.
        desk.library.publish_baseline(desk.cabinet)
        desk.author_desk.grant_review(book_id=BOOK_ID, chapter_ids=["ch1"])
        desk.library.offer_sync("2026-12-07", desk.cabinet)

        # Cross-restart: a fresh environment and desk read only their files.
        review = desk.restart().review_desk
        review.sync()
        verify = review.verify_all()
        assert len(verify["evidence"]) == 1
        check_, = verify["evidence"].values()
        assert check_["signature"] and check_["replay"] == "ok"
        view = review.view_text()
        assert "陈墨" in view and "代办落稿" in view
        assert "rcp-0001 → rev-0001（已落稿）" in view


if __name__ == "__main__":
    check()
    print("The landed hosted revision retains its actual operator after restart.")
    print("The signed evidence still verifies at the review desk after restart.")
