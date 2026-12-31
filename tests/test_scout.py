import json
import unittest
from unittest.mock import patch

from scripts import scout


class FakeResponse:
    def __init__(self, payload=None, text=""):
        self.payload = payload
        self.text = text

    def json(self):
        return self.payload


def devpost_item(name, url, dates="Aug 1 - Aug 17, 2026"):
    return {
        "title": name,
        "url": url,
        "themes": ["Machine Learning/AI"],
        "prize_amount": 5000,
        "submission_period_dates": dates,
    }


def hacklist_page(*records):
    """Build a page the way HackList serves it since its October 2026 redesign."""
    payload = "[" + ",".join(json.dumps(r, separators=(",", ":")) for r in records) + "]"
    half = len(payload) // 2
    pushes = "".join(
        f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>"
        for part in (payload[:half], payload[half:])
    )
    return f'<html><a href="/hackathon/abc">Card</a>{pushes}</html>'


def hacklist_record(kind="hackathons", **changes):
    record = {
        "key": f"{kind}:1", "type": kind, "title": "Agent Hack", "organizer": "Org",
        "description": 'Build "useful" agents.', "amount": "$$12,500", "amountValue": 12500,
        "deadline": "2099-01-10", "format": "Online", "applyUrl": "https://organizer.example/hack",
    }
    record.update(changes)
    return record


class ScoutTests(unittest.TestCase):
    def test_devpost_fetches_open_and_upcoming_with_pagination(self):
        calls = []

        def fake_fetch(_url, **kwargs):
            params = kwargs["params"]
            calls.append(dict(params))
            status = params["status[]"]
            page = params["page"]
            if status == "open" and page == 1:
                return FakeResponse({
                    "hackathons": [devpost_item("Open One", "https://open-one.devpost.com")],
                    "meta": {"total_count": 2, "per_page": 1},
                })
            if status == "open" and page == 2:
                return FakeResponse({
                    "hackathons": [devpost_item("Open Two", "https://open-two.devpost.com")],
                    "meta": {"total_count": 2, "per_page": 1},
                })
            return FakeResponse({
                "hackathons": [devpost_item("Upcoming", "https://upcoming.devpost.com")],
                "meta": {"total_count": 1, "per_page": 9},
            })

        with patch.object(scout, "_fetch", side_effect=fake_fetch):
            rows = scout.fetch_devpost()

        self.assertEqual({row["name"] for row in rows}, {"Open One", "Open Two", "Upcoming"})
        self.assertIn({"challenge_type[]": "online", "status[]": "open", "page": 2}, calls)
        self.assertTrue(any(call["status[]"] == "upcoming" for call in calls))

    def test_devpost_deduplicates_same_event_across_states(self):
        payload = {
            "hackathons": [devpost_item("Same Event", "https://same.devpost.com")],
            "meta": {"total_count": 1, "per_page": 9},
        }
        with patch.object(scout, "_fetch", return_value=FakeResponse(payload)):
            rows = scout.fetch_devpost()
        self.assertEqual(len(rows), 1)

    def test_devpost_extracts_prize_from_markup_label(self):
        item = devpost_item("Markup Prize", "https://markup.devpost.com")
        item["prize_amount"] = "$$<span data-currency-value>685,000</span>"
        payload = {"hackathons": [item], "meta": {"total_count": 1, "per_page": 9}}
        with patch.object(scout, "_fetch", return_value=FakeResponse(payload)):
            rows = scout.fetch_devpost()
        self.assertEqual(rows[0]["prize_usd"], 685_000)
        self.assertEqual(rows[0]["prize_note"], "$685,000")

    def test_devfolio_keeps_online_and_rejects_offline_only_cards(self):
        html = """
        <section><div><a href="https://remote.devfolio.co/"><h3>Remote Build</h3></a>
          <p>Online</p><p>Open</p><p>Starts 18/08/26</p><button>Apply now</button></div></section>
        <section><div><a href="https://local.devfolio.co/"><h3>Local Build</h3></a>
          <p>Offline</p><p>Open</p><p>Starts 22/08/26</p><button>Apply now</button></div></section>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_devfolio()
        self.assertEqual([row["name"] for row in rows], ["Remote Build"])
        self.assertEqual(rows[0]["format"], "online")
        self.assertEqual(rows[0]["start_date"], "2026-08-18")
        self.assertIsNone(rows[0]["deadline"])

    @patch("scripts.scout.date")
    def test_mlh_keeps_only_future_digital_events(self, mock_date):
        mock_date.today.return_value = __import__("datetime").date(2026, 8, 9)
        html = """
        <a href="https://events.mlh.io/events/14000-future-build">Everywhere Future Build AUG 12 - 18 Everywhere, Worldwide Digital</a>
        <a href="https://local.example">Town Local Build AUG 12 - 18 Town, US In-Person</a>
        <a href="https://events.mlh.io/events/13000-old-build">Everywhere Old Build JUN 01 - 07 Everywhere, Worldwide Digital</a>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_mlh()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["deadline"], "2026-08-18")
        self.assertEqual(rows[0]["format"], "online")

    def test_lablab_keeps_current_remote_events_and_skips_finished_or_onsite(self):
        text = """
[![Image 1: IBM Bob 2.0 hackathon](x) Register Online SEP 25 - 27 10 ## IBM Bob 2.0 hackathon 💻 Online Hackathon | 📅 September 25–27, 2026 💰 Prize pool: $10,000](http://lablab.ai/ai-hackathons/ibm-bob-2-hackathon)
[![Image](x) Finished Online JUN 12 - 19 10 ## Old Hackathon 📅 June 12–19, 2026](http://lablab.ai/ai-hackathons/old)
[![Image](x) Register On-site SEP 1 - 2 10 ## Local Hackathon 📍 On-site Only](http://lablab.ai/ai-hackathons/local)
"""
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=text)):
            rows = scout.fetch_lablab()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "IBM Bob 2.0 hackathon")
        self.assertEqual(rows[0]["deadline"], "2026-09-27")
        self.assertEqual(rows[0]["prize_usd"], 10_000)
        self.assertEqual(rows[0]["format"], "online")

    def test_lablab_uses_submission_deadline_and_short_image_title(self):
        text = """[![Image 13: AI GENESIS](x) Register Hybrid OCT 26 - NOV 2 10 ## AI GENESIS AI Genesis is global. 📅 Oct 26 – Nov 3, 2026. All projects must be submitted by end of day on November 2.](http://lablab.ai/ai-hackathons/ai-genesis-2026)"""
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=text)):
            rows = scout.fetch_lablab()
        self.assertEqual(rows[0]["name"], "AI GENESIS")
        self.assertEqual(rows[0]["deadline"], "2026-11-02")

    def test_low_score_candidate_is_preserved_as_unverified(self):
        candidate = scout._candidate_from_item(
            {
                "source": "devpost",
                "url": "https://wellness.devpost.com",
                "name": "Wellness Hackathon",
                "deadline": "2026-08-16",
            },
            0,
            scout_date="2026-08-08",
        )
        self.assertEqual(candidate["theme_fit"], 0)
        self.assertEqual(candidate["verification_status"], "unverified")
        self.assertEqual(candidate["scout_date"], "2026-08-08")

    def test_candidate_url_can_join_database_dedup_state(self):
        existing_urls = {"https://database.example/event"}
        candidates = [{"url": "https://candidate.example/event"}]
        existing_urls.update(scout._candidate_urls(candidates))
        self.assertIn("https://candidate.example/event", existing_urls)

    def test_hacklist_uses_canonical_apply_links_as_unverified_leads(self):
        html = """
        <article aria-label="New Agent Hack, $12,500. View details.">
          <p>Organizer</p><h3>New Agent Hack</h3>
          <p>Build useful autonomous agents with real transactions.</p>
          <a href="https://organizer.example/hackathon">Apply</a>
        </article>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_hacklist()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "hacklist")
        self.assertEqual(rows[0]["url"], "https://organizer.example/hackathon")
        self.assertEqual(rows[0]["prize_usd"], 12500)
        self.assertEqual(rows[0]["prize_note"], "$12,500")
        self.assertEqual(rows[0]["_name_aliases"], ["Organizer New Agent Hack"])
        self.assertIsNone(rows[0]["deadline"])

    def test_hacklist_rejects_non_http_apply_links_and_deduplicates_urls(self):
        html = """
        <article><h3>Unsafe</h3><a href="javascript:alert(1)">Apply</a></article>
        <article><h3>First</h3><a href="https://example.com/event">Apply</a></article>
        <article><h3>Duplicate</h3><a href="https://example.com/event">Apply</a></article>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_hacklist()
        self.assertEqual([row["name"] for row in rows], ["First"])

    def read_hacklist(self, *records):
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=hacklist_page(*records))):
            return scout.fetch_hacklist()

    def test_hacklist_reads_the_embedded_data_of_the_new_layout(self):
        rows = self.read_hacklist(hacklist_record())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "https://organizer.example/hack")
        self.assertEqual(rows[0]["description"], 'Build "useful" agents.')
        self.assertEqual(rows[0]["deadline"], "2099-01-10")
        self.assertEqual((rows[0]["prize_usd"], rows[0]["prize_note"]), (12_500, "$12,500"))
        self.assertEqual(rows[0]["_name_aliases"], ["Org Agent Hack"])

    def test_hacklist_skips_other_types_offline_events_and_unsafe_links(self):
        rows = self.read_hacklist(
            hacklist_record("grants", applyUrl="https://a.example"),
            hacklist_record(format="In-Person", applyUrl="https://b.example"),
            hacklist_record(applyUrl="javascript:alert(1)"),
            hacklist_record(format="Hybrid (Utrecht + Online)", applyUrl="https://c.example"),
            hacklist_record(title="Copy", applyUrl="https://c.example"),
        )
        self.assertEqual([(row["url"], row["format"]) for row in rows], [("https://c.example", "hybrid")])

    def test_hacklist_does_not_invent_prizes_or_deadlines(self):
        rows = self.read_hacklist(
            hacklist_record(amount="Leaderboard (prizes announced Jan 2027)", amountValue=2027, deadline=None),
            hacklist_record(amount="Not published (1st edition awarded $400,000)", applyUrl="https://b.example"),
        )
        self.assertEqual([row["prize_usd"] for row in rows], [0, 0])
        self.assertIsNone(rows[0]["deadline"])

    def test_hacklist_says_so_when_the_layout_is_unreadable(self):
        with patch.object(scout, "_fetch", return_value=FakeResponse(text="<html>new again</html>")):
            with self.assertLogs("scout", "WARNING") as logs:
                self.assertEqual(scout.fetch_hacklist(), [])
        self.assertIn("layout may have changed", logs.output[0])

    def test_usd_amount_handles_compact_and_non_cash_labels(self):
        self.assertEqual(scout._usd_amount("$2M total"), 2_000_000)
        self.assertEqual(scout._usd_amount("$8.75K"), 8_750)
        self.assertEqual(scout._usd_amount("Hardware prizes"), 0)
        self.assertEqual(scout._usd_amount("$37,500 milestone cash if open-sourced"), 37_500)
        self.assertEqual(scout._usd_amount("$1.5 million"), 1_500_000)

    def test_source_name_aliases_match_existing_platform_titles(self):
        item = {
            "name": "Shipaton 2026",
            "_name_aliases": ["RevenueCat Shipaton 2026"],
        }
        self.assertIn(
            scout._name_slug("RevenueCat Shipaton 2026"),
            scout._item_name_slugs(item),
        )

    def test_ethglobal_keeps_hackathons_cleans_titles_and_skips_conferences(self):
        html = """
        <div><a href="/events/ethonline2026">September 4—16 ETHOnline 2026 Async Hackathon Apply</a></div>
        <div><a href="/events/tokyo2026">September 25—27 ETHGlobal Tokyo 2026 IRL Hackathon Apply</a></div>
        <div><a href="/events/pragma-tokyo2026">September 26 Pragma Tokyo 2026 Conference Apply</a></div>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_ethglobal()
        self.assertEqual([row["name"] for row in rows], ["ETHOnline 2026", "ETHGlobal Tokyo 2026"])
        self.assertEqual([row["deadline"] for row in rows], ["2026-09-16", "2026-09-27"])
        self.assertFalse(any("Pragma" in row["name"] for row in rows))

    def test_solana_skips_winners_and_generic_links(self):
        html = """
        <div><a href="/news/old-hackathon-winners">2023 Hackathon Winners</a></div>
        <div><a href="/events">Events</a></div>
        <div><a href="/hackathon/new">New Solana Hackathon</a> December 12, 2099</div>
        """
        with patch.object(scout, "_fetch", return_value=FakeResponse(text=html)):
            rows = scout.fetch_solana()
        self.assertEqual(len(rows), 1)
        self.assertIn("New Solana Hackathon", rows[0]["name"])


if __name__ == "__main__":
    unittest.main()
