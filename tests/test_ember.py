"""Run with: python3 tests/test_ember.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import ember

INBOX = "test@inbox.example"
MONDAY = "2026-11-02"
ICP = {"buyer_titles": ["Head of Sales", "Founder", "Director of Admissions"], "manager_words": ["Manager"],
       "never": ["Intern", "Assistant", "Associate", "Student"], "best_size": [51, 200], "ok_size": [201, 500],
       "industries": ["Real Estate", "Education"], "countries": ["India", "United States"]}
CSV_TEXT = """First Name,Last Name,Email,Job Title,Company,Industry,Employee Count,Country
Asha,Rao,asha@northgate.example,Head of Sales,Northgate Realty Pvt Ltd,Real Estate,120,India
Asha,Rao,asha@northgate.example,Head of Sales,Northgate Realty Pvt Ltd,Real Estate,120,India
Dan,Reyes,dan@cedarhill.example,Director of Admissions,Cedar Hill Academy,Education,180,United States
Kiran,Shah,kiran@lakeview.example,International Sales Manager,Lakeview Homes,Real Estate,300,India
Joe,Park,joe@summit.example,Sales Intern,Summit Auto,Real Estate,140,India
Neha,Kapoor,,Head of Sales,Greenfield Homes,Real Estate,150,India
"""


def body(first, company, step):
    return ("Hi %s,\n\nThe team at %s might get a lot of calls when everyone is busy. Some of them could go cold "
            "before anyone calls back, and that may cost you buyers. Step %s.\n\nWe answer each call in a minute.\n\n"
            "Happy to send a short example. Curious if this might help %s?\n\nBest regards,\nShivain"
            % (first, company, "abcd"[step - 1], company))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        os.environ["EMBER_TODAY"] = MONDAY
        cfg = os.path.join(self.home, "cfg.json")
        with open(cfg, "w") as f:
            json.dump({"name": "Pelican Voice", "sender": "Shivain", "test_inbox": INBOX, "icp": ICP}, f)
        self.run_cli("init", "--config", cfg)
        self.csv = os.path.join(self.home, "leads.csv")
        with open(self.csv, "w") as f:
            f.write(CSV_TEXT)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, ok=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ember.main(["--home", self.home, "--client", "pv"] + list(args))
        data = json.loads(out.getvalue())
        if ok:
            self.assertEqual(code, 0, data)
        return data

    def write(self, lead_id, first, company):
        path = os.path.join(self.home, "e%d.json" % lead_id)
        with open(path, "w") as f:
            json.dump([{"step": s, "subject": ("Re: " if s > 1 else "") + "Enquiry follow up",
                        "body": body(first, company, s)} for s in range(1, 5)], f)
        return self.run_cli("write", "--lead", str(lead_id), "--file", path)

    def ready(self):
        """Imports, scores, writes and approves leads 1 and 2."""
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        self.assertTrue(self.write(1, "Asha", "Northgate Realty")["passed"])
        self.assertTrue(self.write(2, "Dan", "Cedar Hill Academy")["passed"])
        self.run_cli("approve", "--batch", self.run_cli("review")["batch"])

    def send_all(self):
        claimed = self.run_cli("claim")["emails"]
        for e in claimed:
            self.run_cli("sent", "--email", str(e["email_id"]), "--to", e["to"], "--thread-id", "t%d" % e["lead"])
        return claimed


class Scoring(Base):
    def test_import_removes_duplicates(self):
        r = self.run_cli("import", "--file", self.csv)
        self.assertEqual((r["rows"], r["added"], r["duplicates"]), (6, 5, 1))
        self.assertEqual(self.run_cli("import", "--file", self.csv)["added"], 0)

    def test_scores_match_clay_rules(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        got = {self.run_cli("lead", "--lead", str(i))["first"]: self.run_cli("lead", "--lead", str(i))["score"] for i in range(1, 6)}
        self.assertEqual(got, {"Asha": 50, "Dan": 50, "Kiran": 28, "Joe": 25, "Neha": 50})

    def test_international_is_not_intern(self):
        self.assertEqual(ember.score_lead({"title": "International Sales Manager", "size": "100", "industry": "Education", "country": "India"}, ICP)[0], 35)

    def test_no_email_is_never_fit(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        self.assertEqual(self.run_cli("lead", "--lead", "5")["stage"], "below_line")

    def test_size_formats(self):
        self.assertEqual([ember.size_number(x) for x in ["51-200", "1,200", "10k+", "abc", ""]], [51, 1200, 10000, None, None])


class Checks(Base):
    LEAD = {"first": "Sam", "company": "Acme Ltd"}

    def levels(self, subject, text):
        return {r["check"].split(":")[0]: r["level"] for r in ember.check_email(subject, text, self.LEAD)}

    def test_bad_email_is_blocked(self):
        got = self.levels("Quick question about your 3 goals?", "Hi Sam,\n\nCan we book a call? See www.acme.com. What do you think?\n\nBest regards,\nX")
        for name in ("Length", "No meeting ask", "No links or images", "Subject", "2 questions"):
            self.assertEqual(got[name], "bad", name)

    def test_generic_noun_and_unfilled_field_are_blocked(self):
        text = "Hi {{First Name}},\n\nI work with your company on calls and we might help the team at Acme with enquiries when everyone is busy on the phone.\n\nCurious if this might matter?\n\nBest regards,\nX"
        got = self.levels("Enquiries", text)
        self.assertEqual((got["No generic nouns"], got["No unfilled fields"]), ("bad", "bad"))

    def test_failed_email_is_not_stored_and_stops_after_three(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        path = os.path.join(self.home, "bad.json")
        with open(path, "w") as f:
            json.dump([{"step": s, "subject": "x", "body": "too short"} for s in range(1, 5)], f)
        for i in range(3):
            r = self.run_cli("write", "--lead", "1", "--file", path)
            self.assertFalse(r["passed"])
        self.assertEqual(r["stage"], "needs_human")
        self.assertEqual(self.run_cli("lead", "--lead", "1")["emails"], [])


class MustPass(Base):
    """The six rules from the test plan."""

    def test_1_nothing_sends_without_approval(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        self.write(1, "Asha", "Northgate Realty")
        self.run_cli("review")
        self.assertEqual(self.run_cli("claim")["emails"], [])

    def test_2_unsubscribe_gets_nothing_more_ever(self):
        self.ready()
        self.send_all()
        r = self.run_cli("reply", "--lead", "1", "--category", "unsubscribe", "--text", "Remove me")
        self.assertEqual((r["stage"], r["cancelled_emails"]), ("unsubscribed", 3))
        os.environ["EMBER_TODAY"] = "2026-12-01"
        self.assertEqual({e["lead"] for e in self.run_cli("claim")["emails"]}, {2})
        self.assertEqual(self.run_cli("import", "--file", self.csv)["blocked"], 2)

    def test_2b_opt_out_wins_over_a_wrong_label(self):
        self.ready()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Thanks but please unsubscribe me")
        self.assertEqual(r["category"], "unsubscribe")

    def test_3_reply_stops_follow_ups(self):
        self.ready()
        self.send_all()
        self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        os.environ["EMBER_TODAY"] = "2026-11-05"
        self.assertEqual({e["lead"] for e in self.run_cli("claim")["emails"]}, {2})

    def test_4_same_email_never_twice(self):
        self.ready()
        first = self.send_all()
        self.assertEqual(len(first), 2)
        self.assertEqual(self.run_cli("claim")["emails"], [])
        self.assertIn("error", self.run_cli("sent", "--email", str(first[0]["email_id"]), "--to", INBOX, ok=False))

    def test_4b_crash_mid_send_does_not_resend(self):
        self.ready()
        self.assertEqual(len(self.run_cli("claim")["emails"]), 2)
        self.assertEqual(self.run_cli("claim")["emails"], [])
        self.assertEqual(self.run_cli("report")["stuck_mid_send"], 2)

    def test_5_test_mode_only_reaches_test_inbox(self):
        self.ready()
        claimed = self.run_cli("claim")["emails"]
        self.assertEqual({e["to"] for e in claimed}, {INBOX})
        self.assertTrue(all(e["subject"].startswith("[L") for e in claimed))

    def test_5b_wrong_address_pauses_everything(self):
        self.ready()
        e = self.run_cli("claim")["emails"][0]
        self.assertIn("error", self.run_cli("sent", "--email", str(e["email_id"]), "--to", "asha@northgate.example", ok=False))
        self.assertIn("paused", self.run_cli("claim", ok=False)["error"])

    def test_5c_resume_never_resends_a_stuck_email(self):
        self.ready()
        e = self.run_cli("claim")["emails"][0]
        self.run_cli("sent", "--email", str(e["email_id"]), "--to", "wrong@x.example", ok=False)
        self.run_cli("resume")
        self.assertEqual(self.run_cli("claim")["emails"], [])

    def test_5d_new_client_cannot_start_live(self):
        cfg = os.path.join(self.home, "live.json")
        with open(cfg, "w") as f:
            json.dump({"mode": "live", "sender": "x", "test_inbox": INBOX, "icp": ICP}, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ember.main(["--home", self.home, "--client", "other", "init", "--config", cfg])
        self.assertEqual(code, 1)


class Answers(Base):
    def answer(self, reply, text, ok=True):
        path = os.path.join(self.home, "a.txt")
        with open(path, "w") as f:
            f.write(text)
        return self.run_cli("answer", "--reply", str(reply), "--file", path, ok=ok)

    def test_interested_gets_one_answer_only(self):
        self.ready()
        self.send_all()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.assertEqual(len(self.run_cli("answers")["due"]), 1)
        got = self.answer(r["reply"], "Thanks Asha. Happy to share more.")
        self.assertEqual(got["to"], INBOX)
        self.assertIn("error", self.answer(r["reply"], "Thanks Asha.", ok=False))
        self.run_cli("answered", "--reply", str(r["reply"]), "--to", INBOX)
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_no_answer_for_unsubscribe_or_no_thanks(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "unsubscribe", "--text", "Remove me")
        self.run_cli("reply", "--lead", "2", "--category", "not_interested", "--text", "No thanks")
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_owner_takes_over_after_two_answers(self):
        self.ready()
        for i in range(3):
            r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "More please %d" % i)
            if i < 2:
                self.answer(r["reply"], "Thanks Asha.")
                self.run_cli("answered", "--reply", str(r["reply"]), "--to", INBOX)
        self.assertEqual(r["stage"], "needs_human")
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_answer_to_wrong_address_pauses(self):
        self.ready()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.answer(r["reply"], "Thanks Asha.")
        self.run_cli("answered", "--reply", str(r["reply"]), "--to", "asha@northgate.example", ok=False)
        self.assertIn("paused", self.run_cli("claim", ok=False)["error"])

    def test_long_answer_is_refused(self):
        self.ready()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.assertFalse(self.answer(r["reply"], "Asha " + "word " * 130)["passed"])


class Flow(Base):
    def test_sequence_timing_and_order(self):
        self.ready()
        leads = self.run_cli("lead", "--lead", "1")["emails"]
        self.assertEqual([e["due"] for e in leads], ["2026-11-02", "2026-11-05", "2026-11-09", "2026-11-16"])
        self.send_all()
        os.environ["EMBER_TODAY"] = "2026-11-05"
        sent = self.send_all()
        self.assertEqual({e["step"] for e in sent}, {2})
        self.assertEqual(sent[0]["thread_id"], "t%d" % sent[0]["lead"])

    def test_weekend_sends_nothing(self):
        self.ready()
        os.environ["EMBER_TODAY"] = "2026-11-07"
        self.assertEqual(self.run_cli("claim")["emails"], [])

    def test_daily_limit(self):
        self.ready()
        cfg_path = os.path.join(self.home, "pv", "config.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        cfg["daily_limit"] = 1
        with open(cfg_path, "w") as f:
            json.dump(cfg, f)
        self.assertEqual(len(self.send_all()), 1)
        self.assertEqual(self.run_cli("claim")["emails"], [])

    def test_out_of_office_moves_the_sequence(self):
        self.ready()
        self.send_all()
        self.run_cli("reply", "--lead", "1", "--category", "out_of_office", "--until", "2026-11-09")
        os.environ["EMBER_TODAY"] = "2026-11-05"
        self.assertEqual({e["lead"] for e in self.run_cli("claim")["emails"]}, {2})

    def test_not_now_sets_a_weekday_reminder(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "not_now", "--text", "Next quarter")
        self.assertEqual(self.run_cli("lead", "--lead", "1")["remind_on"], "2026-12-02")

    def test_report_numbers_are_true(self):
        self.ready()
        self.send_all()
        self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        r = self.run_cli("report")
        self.assertEqual((r["sent_total"], r["replies"], r["reply_rate_percent"]), (2, {"interested": 1}, 50.0))
        self.assertEqual(r["date"], "Mon 2 Nov 2026")
        self.assertEqual(r["needs_owner"], [])
        self.assertEqual(r["ember_is_answering"][0]["first"], "Asha")
        self.run_cli("reply", "--lead", "2", "--category", "unclear", "--text", "asdf")
        self.assertEqual(self.run_cli("report")["needs_owner"][0]["first"], "Dan")

    def test_out_of_office_is_not_a_real_reply(self):
        self.ready()
        self.send_all()
        self.run_cli("reply", "--lead", "1", "--category", "out_of_office")
        self.assertEqual(self.run_cli("report")["reply_rate_percent"], 0.0)

    def test_same_reply_is_counted_once(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "interested", "--message-id", "m1")
        self.assertTrue(self.run_cli("reply", "--lead", "1", "--category", "interested", "--message-id", "m1")["duplicate"])

    def test_tricky_replies(self):
        cases = {"This sounds good but we have no budget": "not_now", "Remove me from your list": "unsubscribe",
                 "You should speak to our sales head": "wrong_person", "No thanks": "not_interested",
                 "I am out of office until Monday": "out_of_office", "Sounds interesting, tell me more": "interested",
                 "Maybe next quarter": "not_now", "asdf": "unclear",
                 "Sounds interesting. Does it work for calls that come in after office hours?": "interested",
                 "Not interesting for us": "not_interested", "She is no longer with the company": "wrong_person"}
        for text, want in cases.items():
            self.assertEqual(ember.suggest_reply_category(text), want, text)


class Fixes(Base):
    """One test for each bug found in the 10 Nov 2026 review."""
    answer = Answers.answer

    def emails(self, lead_id):
        return self.run_cli("lead", "--lead", str(lead_id))["emails"]

    def test_batch_keeps_its_id_until_approved(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        self.write(1, "Asha", "Northgate Realty")
        first = self.run_cli("review")["batch"]
        os.environ["EMBER_TODAY"] = "2026-11-03"
        self.assertEqual(self.run_cli("review")["batch"], first)
        self.write(2, "Dan", "Cedar Hill Academy")
        r = self.run_cli("review")
        self.assertNotEqual(r["batch"], first)
        self.assertEqual([b["leads"] for b in r["waiting_batches"]], [1, 1])
        self.assertEqual(self.run_cli("approve", "--batch", first)["approved_leads"], 1)
        self.assertEqual(self.run_cli("report")["waiting_batches"], [{"batch": r["batch"], "leads": 1}])

    def test_weekend_approval_keeps_the_gaps(self):
        os.environ["EMBER_TODAY"] = "2026-11-07"
        self.ready()
        self.assertEqual([e["due"] for e in self.emails(1)], ["2026-11-09", "2026-11-12", "2026-11-16", "2026-11-23"])

    def test_late_send_pushes_follow_ups_back(self):
        self.ready()
        os.environ["EMBER_TODAY"] = "2026-11-09"
        self.assertEqual({e["step"] for e in self.send_all()}, {1})
        self.assertEqual(self.run_cli("claim")["emails"], [])
        self.assertEqual([e["due"] for e in self.emails(1)][1:], ["2026-11-12", "2026-11-16", "2026-11-23"])

    def test_last_email_finishes_the_lead(self):
        self.ready()
        for day in ("2026-11-02", "2026-11-05", "2026-11-09", "2026-11-16"):
            os.environ["EMBER_TODAY"] = day
            self.send_all()
        self.assertEqual(self.run_cli("lead", "--lead", "1")["stage"], "finished")

    def test_newer_reply_cancels_a_waiting_answer(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.run_cli("reply", "--lead", "1", "--category", "not_interested", "--text", "Actually no thanks")
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_opted_out_person_is_never_auto_answered(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "unsubscribe", "--text", "Remove me")
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.assertEqual(r["stage"], "needs_human")
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_out_of_office_keeps_a_reminder_and_never_pulls_dates_forward(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "not_now", "--text", "Next quarter")
        self.run_cli("reply", "--lead", "1", "--category", "out_of_office")
        self.assertEqual(self.run_cli("lead", "--lead", "1")["remind_on"], "2026-12-02")
        self.run_cli("reply", "--lead", "2", "--category", "out_of_office", "--until", "2026-10-01")
        self.assertEqual(self.emails(2)[0]["due"], "2026-11-02")

    def test_failed_answer_can_be_retried(self):
        self.ready()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.answer(r["reply"], "Thanks Asha.")
        self.assertEqual(self.run_cli("report")["stuck_mid_answer"], 1)
        self.run_cli("answer-failed", "--reply", str(r["reply"]), "--reason", "Gmail error")
        self.assertTrue(self.answer(r["reply"], "Thanks Asha.")["passed"])

    def test_no_answer_after_the_lead_moves_on(self):
        self.ready()
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.run_cli("meeting", "--lead", "1")
        self.assertEqual(self.run_cli("answers")["due"], [])
        self.assertIn("error", self.answer(r["reply"], "Thanks Asha.", ok=False))

    def test_match_handles_names_threads_and_missing_leads(self):
        self.ready()
        self.send_all()
        self.assertIsNone(self.run_cli("match", "--subject", "Re: [L99] Enquiry")["lead"])
        self.assertEqual(self.run_cli("match", "--sender", "Asha Rao <ASHA@northgate.example>")["lead"], 1)
        self.assertEqual(self.run_cli("match", "--sender", "someone@else.example", "--thread-id", "t2")["lead"], 2)

    def test_import_drops_bad_emails(self):
        path = os.path.join(self.home, "odd.csv")
        with open(path, "w") as f:
            f.write("First Name,Last Name,Email,Job Title,Company\nRia,Sen,n/a,Founder,Brightside\n,,one@solo.example,Founder,Solo\n,,two@solo.example,Founder,Solo\n")
        r = self.run_cli("import", "--file", path)
        self.assertEqual((r["added"], r["bad_emails"], r["duplicates"]), (3, 1, 0))
        self.assertEqual(self.run_cli("lead", "--lead", "1")["email"], "")

    def test_reply_rate_counts_each_lead_once(self):
        self.ready()
        self.send_all()
        for text in ("Tell me more", "Sounds good"):
            self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", text)
        self.assertEqual(self.run_cli("report")["reply_rate_percent"], 50.0)

    def test_suppress_takes_the_lead_out(self):
        self.ready()
        self.run_cli("suppress", "--value", " @Northgate.example ")
        self.assertEqual(self.run_cli("lead", "--lead", "1")["stage"], "suppressed")
        self.assertEqual({e["lead"] for e in self.run_cli("claim")["emails"]}, {2})

    def test_bad_input_comes_back_as_json(self):
        self.ready()
        self.assertIn("error", self.run_cli("reply", "--lead", "1", "--category", "out_of_office", "--until", "soon", ok=False))
        self.assertIn("error", self.run_cli("reject", "--lead", "99", ok=False))
        path = os.path.join(self.home, "broken.json")
        with open(path, "w") as f:
            f.write("")
        self.assertIn("error", self.run_cli("write", "--lead", "3", "--file", path, ok=False))

    def test_email_checks_added(self):
        lead = {"first": "Sam", "company": "Housing.com"}
        text = ("Hi Sam, the team at Housing.com might get a lot of calls when everyone is busy.\n\nThanks for the "
                "time you gave this. Some calls could go cold before anyone rings back, and that may cost buyers.\n\n"
                "Happy to send a short example. Curious if this might help Housing.com?\n\nThanks,\nShivain")
        got = {r["check"].split(":")[0]: r["level"] for r in ember.check_email("Busy phones", text, lead)}
        self.assertEqual((got["Length"], got["No links or images"], got["No em dashes"]), ("ok", "ok", "ok"))
        dash = {r["check"]: r["level"] for r in ember.check_email("Busy phones", text.replace(", and", " — and"), lead)}
        self.assertEqual(dash["No em dashes"], "bad")
        ask = {r["check"]: r["level"] for r in ember.check_email("Busy phones", text.replace("Curious if this might help Housing.com?", "Open to a quick call at Housing.com?"), lead)}
        self.assertEqual(ask["No meeting ask"], "bad")

    def test_bounce_stops_everything_and_is_not_a_reply(self):
        self.ready()
        self.send_all()
        text = "Delivery Status Notification (Failure). Address not found."
        self.assertEqual(ember.suggest_reply_category(text), "bounced")
        r = self.run_cli("reply", "--lead", "1", "--category", "bounced", "--text", text)
        self.assertEqual((r["stage"], r["cancelled_emails"]), ("bounced", 3))
        self.assertEqual(self.run_cli("report")["reply_rate_percent"], 0.0)
        self.assertEqual(self.run_cli("import", "--file", self.csv)["blocked"], 2)

    def test_same_text_without_an_id_is_counted_once(self):
        self.ready()
        self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")
        self.assertTrue(self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "Tell me more")["duplicate"])

    def test_meeting_lead_is_left_to_the_owner(self):
        self.ready()
        self.run_cli("meeting", "--lead", "1")
        r = self.run_cli("reply", "--lead", "1", "--category", "interested", "--text", "See you then")
        self.assertEqual(r["stage"], "meeting")
        self.assertEqual(self.run_cli("answers")["due"], [])

    def test_reopen_lets_a_waiting_email_be_rewritten(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        self.write(1, "Asha", "Northgate Realty")
        self.run_cli("review")
        self.assertEqual(self.run_cli("reopen", "--lead", "1", "--reason", "fact too loose")["stage"], "researched")
        self.assertEqual(self.run_cli("review")["batch"], None)
        self.assertTrue(self.write(1, "Asha", "Northgate Realty")["passed"])
        self.run_cli("approve", "--batch", self.run_cli("review")["batch"])
        self.assertIn("error", self.run_cli("reopen", "--lead", "1", ok=False))

    def test_threads_lists_who_to_look_for(self):
        self.ready()
        self.send_all()
        self.run_cli("reply", "--lead", "2", "--category", "unsubscribe", "--text", "Remove me")
        t = self.run_cli("threads")["threads"]
        self.assertEqual([(x["lead"], x["subject_tag"], x["reply_from"], x["thread_id"]) for x in t], [(1, "[L1]", INBOX, "t1")])

    def test_daily_cap_cannot_be_raised(self):
        cfg = os.path.join(self.home, "big.json")
        with open(cfg, "w") as f:
            json.dump({"sender": "x", "test_inbox": INBOX, "icp": ICP, "daily_limit": 500}, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ember.main(["--home", self.home, "--client", "big", "init", "--config", cfg]), 1)
        self.assertEqual(ember.HARD_DAILY_LIMIT, 50)

    def test_export_headers_from_other_tools(self):
        path = os.path.join(self.home, "apollo.csv")
        with open(path, "w") as f:
            f.write("First Name,Last Name,Title,Company Name for Emails,Email,# Employees,Industry,Location,Person Linkedin Url\n"
                    "Ria,Sen,Founder,Brightside,ria@brightside.example,120,Real Estate,\"Bengaluru, Karnataka, India\",https://linkedin.example/ria\n")
        self.run_cli("import", "--file", path)
        self.run_cli("score")
        lead = self.run_cli("lead", "--lead", "1")
        self.assertEqual((lead["score"], lead["company"], lead["linkedin"]), (50, "Brightside", "https://linkedin.example/ria"))

    def test_subject_name_and_repeated_emails_are_blocked(self):
        got = {r["check"]: r["level"] for r in ember.check_email("Sam question", body("Sam", "Acme", 1), {"first": "Sam", "company": "Acme Ltd"})}
        self.assertEqual(got["No name in subject"], "bad")
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        path = os.path.join(self.home, "same.json")
        with open(path, "w") as f:
            json.dump([{"step": s, "subject": ("Re: " if s > 1 else "") + "Enquiry follow up",
                        "body": body("Asha", "Northgate Realty", 1)} for s in range(1, 5)], f)
        r = self.run_cli("write", "--lead", "1", "--file", path)
        self.assertEqual({x["check"] for x in r["failed"]}, {"Four different emails"})

    def test_follow_up_subject_must_match(self):
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        path = os.path.join(self.home, "subj.json")
        with open(path, "w") as f:
            json.dump([{"step": s, "subject": "Enquiry follow up" if s == 1 else "Something new",
                        "body": body("Asha", "Northgate Realty", s)} for s in range(1, 5)], f)
        r = self.run_cli("write", "--lead", "1", "--file", path)
        self.assertEqual({x["check"] for x in r["failed"]}, {"Follow-up subject"})


class MailCheck(Base):
    """The DNS API step: leads whose email domain cannot take email are held before anyone writes to them."""

    def fake(self, answers):
        calls = []

        def lookup(domain):
            calls.append(domain)
            return answers.get(domain, ("yes", "mail server mx." + domain))
        old = ember.MAIL_LOOKUP
        ember.MAIL_LOOKUP = lookup
        self.addCleanup(setattr, ember, "MAIL_LOOKUP", old)
        return calls

    def test_dead_domain_is_held_and_logged(self):
        self.fake({"cedarhill.example": ("no", "domain does not exist")})
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        r = self.run_cli("check-mail")
        self.assertEqual([h["domain"] for h in r["held_no_mail"]], ["cedarhill.example"])
        stages = {x["first"]: x["stage"] for x in [self.run_cli("lead", "--lead", str(i)) for i in (1, 2)]}
        self.assertEqual(stages, {"Asha": "fit", "Dan": "no_mail"})
        self.assertNotIn(2, [l["id"] for l in self.run_cli("todo")["leads"]])
        self.assertIn("domain does not exist", self.run_cli("lead", "--lead", "2")["why"])

    def test_each_domain_is_asked_once(self):
        calls = self.fake({})
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        first = self.run_cli("check-mail")
        self.assertEqual(first["api_calls"], len(set(calls)))
        again = self.run_cli("check-mail")
        self.assertEqual(again["api_calls"], 0)

    def test_api_down_never_blocks_a_lead(self):
        self.fake({"northgate.example": ("unknown", "DNS API not reachable (URLError)"),
                   "cedarhill.example": ("unknown", "DNS API not reachable (URLError)")})
        self.run_cli("import", "--file", self.csv)
        self.run_cli("score")
        r = self.run_cli("check-mail")
        self.assertEqual(r["held_no_mail"], [])
        self.assertGreater(r["could_not_check"], 0)
        self.assertEqual(self.run_cli("lead", "--lead", "1")["stage"], "fit")

    def test_reads_the_dns_api_answer(self):
        import urllib.request

        def answer(payload):
            class R(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return lambda req, timeout=10: R(json.dumps(payload).encode())
        old = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", old)
        urllib.request.urlopen = answer({"Status": 0, "Answer": [{"type": 15, "data": "10 smtp.google.com."}]})
        self.assertEqual(ember.lookup_mail_servers("acme.com"), ("yes", "mail server smtp.google.com"))
        urllib.request.urlopen = answer({"Status": 3})
        self.assertEqual(ember.lookup_mail_servers("nope.com")[0], "no")
        urllib.request.urlopen = answer({"Status": 0, "Answer": [{"type": 15, "data": "0 ."}]})
        self.assertEqual(ember.lookup_mail_servers("nomail.com"), ("no", "domain says it accepts no email"))
        urllib.request.urlopen = answer({"Status": 0})
        self.assertEqual(ember.lookup_mail_servers("bare.com"), ("no", "no mail server listed"))


if __name__ == "__main__":
    unittest.main()
