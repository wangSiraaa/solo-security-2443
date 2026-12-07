"""An authorized stale proof is held rather than overwriting the chapter.

Also checks the review-desk angle: the pending-merge evidence is consumed as
"not landed", the unpublished proposal text never leaks into review output,
and the missing-items report calls it a delayed judgment (旧底本待合并).
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proofdesk.environment import BOOK_ID, DeskEnvironment
from proofdesk.scenario import setup_mandate_and_pass


def check():
    with TemporaryDirectory() as directory:
        desk = DeskEnvironment(Path(directory))
        mandate, task_pass = setup_mandate_and_pass(desk)
        desk.author_desk.submit_self_edit(
            book_id=BOOK_ID, chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "人声顶沸", "new": "人声鼎沸"}],
            summary="First confirmed revision",
        )
        desk.deliver_to_library()
        current = desk.library.chapter_text("ch1")
        desk.terminal.submit_portable(
            mandate=mandate, task_pass=task_pass, book_id=BOOK_ID,
            chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "穿过灯市", "new": "走过灯市"}],
            summary="Authorized proof prepared before the accepted edit",
        )
        outcome, = desk.deliver_to_library()
        assert outcome["status"] == "pending_merge"
        assert "stale_base_revision" in outcome["reasons"]
        assert desk.library.chapter_text("ch1") == current

        # The review desk consumes the pending evidence as "not landed".
        desk.library.publish_baseline(desk.cabinet)
        desk.author_desk.grant_review(book_id=BOOK_ID, chapter_ids=["ch1"])
        desk.library.offer_sync("2026-12-07", desk.cabinet)
        review = desk.restart().review_desk
        review.sync()
        view = review.view_text()
        assert "merge-001" in view and "仍待合并" in view
        assert "走过灯市" not in view  # unpublished proposal must not leak
        assert "rcp-0002 → merge-001（仍待合并，未生效）" in view
        missing = review.missing_text()
        assert "延迟判断" in missing and "merge-001" in missing


if __name__ == "__main__":
    check()
    print("An authorized stale proof is queued; the confirmed chapter stays intact.")
    print("The review desk reports it as a delayed judgment, never as landed.")
