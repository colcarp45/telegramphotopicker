import asyncio
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


class TestTelegramPhotoPickerAndRewards(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmpdir.name
        os.environ["DISABLE_POLLING"] = "1"
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN"
        os.environ["TARGET_CHAT_ID"] = "987654321"
        os.environ["ADMIN_CHAT_ID"] = "111222333"
        os.environ["WEB_PASSWORD"] = ""

        import app as app_module

        importlib.reload(app_module)
        self.app_module = app_module
        self.client = TestClient(app_module.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmpdir.cleanup()

    def test_status_and_local_upload_and_multi_send(self):
        r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["admin_configured"])
        self.assertEqual(r.json()["total_photos"], 0)

        r1 = self.client.post(
            "/api/photos/upload",
            files={"file": ("cat.jpg", b"\xff\xd8\xff\xe0fakejpg1", "image/jpeg")},
        )
        r2 = self.client.post(
            "/api/photos/upload",
            files={"file": ("dog.png", b"\x89PNG\r\n\x1a\nfakepng2", "image/png")},
        )
        id1, id2 = r1.json()["id"], r2.json()["id"]

        with patch.object(
            self.app_module.tg_client,
            "send_media_group_files",
            new=AsyncMock(return_value=[{"message_id": 10}, {"message_id": 11}]),
        ) as mock_album:
            send_res = self.client.post(
                "/api/send",
                json={"photo_ids": [id1, id2], "caption": "Today's picks", "send_as_album": True},
            )
            self.assertEqual(send_res.status_code, 200)
            self.assertEqual(send_res.json()["sent_count"], 2)
            mock_album.assert_awaited_once()

        status = self.client.get("/api/status").json()
        self.assertEqual(status["today_count"], 2)

    def test_clothing_and_verification_uploads_award_points_and_notify_admin(self):
        fake_client = AsyncMock()
        counter = {"n": 0}

        async def fake_download(file_id, dest_dir: Path):
            counter["n"] += 1
            name = f"tg_{counter['n']}.jpg"
            (dest_dir / name).write_bytes(b"fake-photo")
            return name

        fake_client.download_file.side_effect = fake_download

        # 1. User taps "Upload Clothing Picture"
        cb_clothing = {
            "update_id": 1,
            "callback_query": {
                "id": "cb1",
                "from": {"id": 555, "first_name": "Alex", "username": "alex_tg"},
                "message": {"chat": {"id": 555}},
                "data": "action:upload_clothing",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(cb_clothing, fake_client))

        # 2. User sends clothing photo -> added to gallery, +5 pts, forwarded to admin
        photo_msg_1 = {
            "update_id": 2,
            "message": {
                "chat": {"id": 555},
                "from": {"id": 555, "first_name": "Alex", "username": "alex_tg"},
                "photo": [{"file_id": "f1", "file_unique_id": "u1"}],
                "caption": "Blue jacket",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(photo_msg_1, fake_client))

        self.assertEqual(len(self.client.get("/api/photos").json()), 1)
        users = self.client.get("/api/users").json()
        self.assertEqual(users[0]["points"], 5)

        # 3. User taps "Upload Verification Picture"
        cb_verify = {
            "update_id": 3,
            "callback_query": {
                "id": "cb2",
                "from": {"id": 555, "first_name": "Alex", "username": "alex_tg"},
                "message": {"chat": {"id": 555}},
                "data": "action:upload_verification",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(cb_verify, fake_client))

        # 4. User sends verification photo -> NOT added to gallery, +10 pts, forwarded to admin
        photo_msg_2 = {
            "update_id": 4,
            "message": {
                "chat": {"id": 555},
                "from": {"id": 555, "first_name": "Alex", "username": "alex_tg"},
                "photo": [{"file_id": "f2", "file_unique_id": "u2"}],
                "caption": "Done!",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(photo_msg_2, fake_client))

        # Gallery still has only the 1 clothing photo; submissions has 2
        self.assertEqual(len(self.client.get("/api/photos").json()), 1)
        self.assertEqual(len(self.client.get("/api/submissions").json()), 2)
        users = self.client.get("/api/users").json()
        self.assertEqual(users[0]["points"], 15)
        # Admin received both photos via send_photo_file
        self.assertEqual(fake_client.send_photo_file.await_count, 2)

    def test_three_random_rewards_persist_reroll_and_notify_admin(self):
        fake_client = AsyncMock()

        # Register user via /menu and give them 100 points via API
        menu_upd = {
            "update_id": 10,
            "message": {
                "chat": {"id": 777},
                "from": {"id": 777, "first_name": "Sam", "username": "sam_u"},
                "text": "/menu",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(menu_upd, fake_client))
        self.client.post("/api/users/777/points", json={"delta": 100, "reason": "Starter bonus"})

        # Open rewards twice -> must return the exact same 3 choices both times
        cb_rewards = {
            "update_id": 11,
            "callback_query": {
                "id": "cb_r1",
                "from": {"id": 777, "first_name": "Sam", "username": "sam_u"},
                "message": {"chat": {"id": 777}},
                "data": "action:rewards",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(cb_rewards, fake_client))
        choices_first = self.client.get("/api/users").json()[0]["current_choices"]
        self.assertEqual(len(choices_first), 3)

        asyncio.run(self.app_module.handle_telegram_update(cb_rewards, fake_client))
        choices_second = self.client.get("/api/users").json()[0]["current_choices"]
        self.assertEqual(choices_first, choices_second)

        # Re-roll -> deducts 2 pts and gives 3 choices
        cb_reroll = {
            "update_id": 12,
            "callback_query": {
                "id": "cb_rr",
                "from": {"id": 777, "first_name": "Sam", "username": "sam_u"},
                "message": {"chat": {"id": 777}},
                "data": "action:reroll",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(cb_reroll, fake_client))
        user_after_reroll = self.client.get("/api/users").json()[0]
        self.assertEqual(user_after_reroll["points"], 98)
        self.assertEqual(len(user_after_reroll["current_choices"]), 3)

        # Find one of the active rolled reward IDs directly from DB and redeem it
        with self.app_module.get_db() as conn:
            import json
            raw = conn.execute(
                "SELECT current_reward_choices FROM users WHERE telegram_user_id = '777'"
            ).fetchone()[0]
            rolled_ids = json.loads(raw)
            chosen_id = rolled_ids[0]
            chosen_reward = conn.execute(
                "SELECT title, cost FROM rewards WHERE id = ?", (chosen_id,)
            ).fetchone()

        fake_client.send_text.reset_mock()
        cb_redeem = {
            "update_id": 13,
            "callback_query": {
                "id": "cb_red",
                "from": {"id": 777, "first_name": "Sam", "username": "sam_u"},
                "message": {"chat": {"id": 777}},
                "data": f"redeem:{chosen_id}",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(cb_redeem, fake_client))

        # Balance reduced, choices cleared, redemption logged, and ADMIN_CHAT_ID notified
        user_final = self.client.get("/api/users").json()[0]
        self.assertEqual(user_final["points"], 98 - chosen_reward["cost"])
        self.assertEqual(user_final["current_choices"], [])

        redemptions = self.client.get("/api/redemptions").json()
        self.assertEqual(len(redemptions), 1)
        self.assertEqual(redemptions[0]["reward_title"], chosen_reward["title"])

        admin_calls = [
            c for c in fake_client.send_text.await_args_list if str(c.args[0]) == "111222333"
        ]
        self.assertEqual(len(admin_calls), 1)
        self.assertIn(chosen_reward["title"], admin_calls[0].args[1])

        # Verify the redeemed reward's cost increased by +5 and times_redeemed incremented
        with self.app_module.get_db() as conn:
            updated_reward = conn.execute(
                "SELECT cost, base_cost, times_redeemed FROM rewards WHERE id = ?", (chosen_id,)
            ).fetchone()
        self.assertEqual(updated_reward["cost"], chosen_reward["cost"] + 5)
        self.assertEqual(updated_reward["base_cost"], chosen_reward["cost"])
        self.assertEqual(updated_reward["times_redeemed"], 1)

        # Reset cost endpoint restores starting cost
        reset_res = self.client.post(f"/api/rewards/{chosen_id}/reset-cost")
        self.assertEqual(reset_res.status_code, 200)
        self.assertEqual(reset_res.json()["cost"], chosen_reward["cost"])

    def test_admin_addreward_command_and_permissions(self):
        fake_client = AsyncMock()

        # Non-admin user cannot use /addreward
        non_admin_upd = {
            "update_id": 20,
            "message": {
                "chat": {"id": 999},
                "from": {"id": 999, "first_name": "Guest"},
                "text": "/addreward 15 Sneaky Reward",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(non_admin_upd, fake_client))
        rewards_before = self.client.get("/api/rewards").json()
        self.assertFalse(any(r["title"] == "Sneaky Reward" for r in rewards_before))

        # Admin (ADMIN_CHAT_ID = 111222333) adds a reward with starting cost 25
        admin_upd = {
            "update_id": 21,
            "message": {
                "chat": {"id": 111222333},
                "from": {"id": 111222333, "first_name": "Admin"},
                "text": "/addreward 25 Ice Cream Run | Any two scoops",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(admin_upd, fake_client))
        rewards_after = self.client.get("/api/rewards").json()
        added = [r for r in rewards_after if r["title"] == "Ice Cream Run"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["cost"], 25)
        self.assertEqual(added[0]["base_cost"], 25)
        self.assertEqual(added[0]["description"], "Any two scoops")

    def test_rarity_weighting_and_gamble_upgrade_diminishing_odds(self):
        fake_client = AsyncMock()

        # Verify /addreward with explicit rarity
        admin_upd = {
            "update_id": 30,
            "message": {
                "chat": {"id": 111222333},
                "from": {"id": 111222333, "first_name": "Admin"},
                "text": "/addreward 50 rare Weekend Getaway | Pick a nearby spot",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(admin_upd, fake_client))
        rewards = self.client.get("/api/rewards").json()
        rare_added = [r for r in rewards if r["title"] == "Weekend Getaway"]
        self.assertEqual(len(rare_added), 1)
        self.assertEqual(rare_added[0]["rarity"], "rare")

        # Verify weighted distribution over many rolls: basic > uncommon > rare
        with self.app_module.get_db() as conn:
            active = conn.execute("SELECT * FROM rewards WHERE active = 1").fetchall()
            rarity_by_id = {int(r["id"]): r["rarity"] for r in active}
            settings = self.app_module.get_settings(conn)
            counts = {"basic": 0, "uncommon": 0, "rare": 0}
            for _ in range(400):
                picks = self.app_module.weighted_pick_rewards(active, 3, settings)
                for pid in picks:
                    counts[rarity_by_id[pid]] += 1
        self.assertGreater(counts["basic"], counts["uncommon"])
        self.assertGreater(counts["uncommon"], counts["rare"])

        # Register user with 100 pts and set 3 basic rewards as their current choices
        menu_upd = {
            "update_id": 31,
            "message": {
                "chat": {"id": 888},
                "from": {"id": 888, "first_name": "Taylor"},
                "text": "/menu",
            },
        }
        asyncio.run(self.app_module.handle_telegram_update(menu_upd, fake_client))
        self.client.post("/api/users/888/points", json={"delta": 100, "reason": "Test pts"})

        with self.app_module.get_db() as conn:
            import json
            basic_ids = [
                int(r["id"])
                for r in conn.execute("SELECT id FROM rewards WHERE rarity = 'basic' LIMIT 3").fetchall()
            ]
            conn.execute(
                "UPDATE users SET current_reward_choices = ?, gamble_success_streak = 0 WHERE telegram_user_id = '888'",
                (json.dumps(basic_ids),),
            )

        # Gamble 1: force win (random() -> 0.10 => 10 < 70%). Should upgrade one basic -> uncommon, streak -> 1 (next chance 55%)
        cb_gamble = {
            "update_id": 32,
            "callback_query": {
                "id": "cb_g1",
                "from": {"id": 888, "first_name": "Taylor"},
                "message": {"chat": {"id": 888}},
                "data": "action:gamble",
            },
        }
        with patch.object(self.app_module.random, "random", return_value=0.10):
            asyncio.run(self.app_module.handle_telegram_update(cb_gamble, fake_client))

        with self.app_module.get_db() as conn:
            import json
            u = conn.execute("SELECT points, gamble_success_streak, current_reward_choices FROM users WHERE telegram_user_id = '888'").fetchone()
            self.assertEqual(u["points"], 95)
            self.assertEqual(u["gamble_success_streak"], 1)
            new_ids = json.loads(u["current_reward_choices"])
            rarities = [rarity_by_id[i] for i in new_ids]
            self.assertEqual(rarities.count("uncommon"), 1)
            self.assertEqual(rarities.count("basic"), 2)

        # Gamble 2: roll 0.60 (60%). Would have won at 70%, but now chance dropped to 55% -> MUST FAIL!
        with patch.object(self.app_module.random, "random", return_value=0.60):
            asyncio.run(self.app_module.handle_telegram_update(cb_gamble, fake_client))

        with self.app_module.get_db() as conn:
            import json
            u2 = conn.execute("SELECT points, gamble_success_streak, current_reward_choices FROM users WHERE telegram_user_id = '888'").fetchone()
            self.assertEqual(u2["points"], 90)  # Spent 5 pts
            self.assertEqual(u2["gamble_success_streak"], 1)  # Unchanged on failure
            self.assertEqual(json.loads(u2["current_reward_choices"]), new_ids)  # Choices unchanged



    def test_download_database_backup(self):
        res = self.client.get("/api/backup/db")
        self.assertEqual(res.status_code, 200)
        self.assertIn('attachment; filename="photos_backup_', res.headers.get("content-disposition", ""))
        self.assertTrue(res.content.startswith(b"SQLite format 3\x00"))



    def test_password_protection_and_healthz(self):
        os.environ["WEB_PASSWORD"] = "super-secret-123"
        importlib.reload(self.app_module)
        with TestClient(self.app_module.app) as auth_client:
            # Health check stays open for Railway
            self.assertEqual(auth_client.get("/healthz").status_code, 200)
            # Protected APIs reject unauthenticated requests
            self.assertEqual(auth_client.get("/api/status").status_code, 401)
            self.assertEqual(auth_client.get("/api/backup/db").status_code, 401)

            # Wrong password fails
            bad = auth_client.post("/api/auth/login", json={"password": "wrong"})
            self.assertEqual(bad.status_code, 401)

            # Correct password sets HttpOnly session cookie
            ok = auth_client.post("/api/auth/login", json={"password": "super-secret-123"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(auth_client.get("/api/status").status_code, 200)
            self.assertEqual(auth_client.get("/api/backup/db").status_code, 200)

            # Logout revokes access
            auth_client.post("/api/auth/logout")
            self.assertEqual(auth_client.get("/api/status").status_code, 401)


if __name__ == "__main__":
    unittest.main()
