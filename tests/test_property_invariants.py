"""Property-based & formal invariant tests encoding Lumina Album's bug history.

Every bug class fixed in git history and every implicit domain invariant is
checked across randomized/adversarial inputs (deterministic seed for CI speed
and reproducibility):
  1. Path canonicalization (idempotence, macOS/Windows case, symlinks, sandbox containment)
  2. Deletion & SD-card safety (originals outside trash/card can never be touched)
  3. Complete-linkage duplicate clustering (clique, folder/aspect invariants, BLAS parity)
  4. Face/pet & vector similarity (NaN/Inf safety, metric bounds, DBSCAN & batch parity)
  5. Trips clustering (Haversine metric axioms, no stale GPS carry-over, permutation invariance)
  6. Database invariants (stats conservation, manual location immutability, SQL==Python sort)
  7. Hidden folder non-leakage, UI state bounds, LAN readonly security & prompt idempotence
"""

from __future__ import annotations

import math
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from photo_reviewer.api_client import strip_json_format
from photo_reviewer.cards import CardError, card_path_for
from photo_reviewer.config import Config
from photo_reviewer.db import Database, sort_photos
from photo_reviewer.duplicates import (
    ASPECT_TOLERANCE,
    _compatible,
    group_duplicates,
    group_duplicates_vector,
)
from photo_reviewer.faces import (
    cluster_embeddings_dbscan,
    compute_centroid,
    cosine_distance,
    decode_embedding,
    encode_embedding,
    l2_normalize,
)
from photo_reviewer.paths import canonical_path, is_in_named_dir, is_within, same_path
from photo_reviewer.server import create_app
from photo_reviewer.trips import cluster_trips, haversine_km
from photo_reviewer.vectors import batch_cosine_scores, cosine_similarity


class PathAndDeletionSafetyProperties(unittest.TestCase):
    def test_canonical_path_idempotence_and_case_symlink_invariants(self) -> None:
        rng = random.Random(101)
        with tempfile.TemporaryDirectory() as tmp:
            real_root = canonical_path(tmp)
            target = os.path.join(real_root, "Album_2025", "SubDir")
            os.makedirs(target, exist_ok=True)
            link = os.path.join(real_root, "album_link")
            os.symlink(target, link)

            # Idempotence across existing, symlinked, and non-existent paths.
            samples = [
                real_root,
                target,
                link,
                os.path.join(target, "missing_photo.jpg"),
                os.path.join(link, "nested", "ghost.jpg"),
                os.path.join(target, "..", "SubDir"),
            ]
            for s in samples:
                c1 = canonical_path(s)
                c2 = canonical_path(c1)
                self.assertEqual(c1, c2)
            self.assertEqual(canonical_path(link), canonical_path(target))
            self.assertTrue(same_path(link, target))

            # On case-insensitive filesystems (macOS APFS / Windows), arbitrary
            # case permutations of an existing path resolve identically.
            if sys.platform in ("darwin", "win32"):
                for _ in range(30):
                    mutated = "".join(
                        ch.upper() if rng.random() < 0.5 else ch.lower()
                        for ch in target
                    )
                    self.assertEqual(canonical_path(mutated), canonical_path(target))
                    self.assertTrue(same_path(mutated, target))

    def test_is_within_rejects_sibling_prefixes_and_traversal(self) -> None:
        rng = random.Random(102)
        with tempfile.TemporaryDirectory() as tmp:
            root = canonical_path(tmp)
            parent = os.path.join(root, "album")
            os.makedirs(parent, exist_ok=True)
            for suffix in ("2", "_backup", "-old", " copy", ".trash"):
                sibling = parent + suffix
                os.makedirs(sibling, exist_ok=True)
                self.assertFalse(is_within(os.path.join(sibling, "a.jpg"), parent))
            for depth in range(1, 6):
                rel = os.path.join(*([".."] * depth), "outside.jpg")
                self.assertFalse(is_within(os.path.join(parent, rel), parent))
            for _ in range(30):
                parts = [f"d{rng.randint(0, 9)}" for _ in range(rng.randint(1, 4))]
                child = os.path.join(parent, *parts, "img.jpg")
                self.assertTrue(is_within(child, parent))

    def test_is_in_named_dir_and_card_path_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = canonical_path(tmp)
            # Files NOT inside a .photo-trash directory must always be refused.
            adversarial_outside = [
                os.path.join(root, "a.jpg"),
                os.path.join(root, ".photo-trash"),  # file itself, not inside dir
                os.path.join(root, ".photo-trash-2", "a.jpg"),
                os.path.join(root, "my.photo-trash", "a.jpg"),
                os.path.join(root, ".photo-trash", "..", "live.jpg"),
            ]
            for path in adversarial_outside:
                self.assertFalse(is_in_named_dir(path, ".photo-trash"), msg=path)

            # Files nested 1..4 levels inside .photo-trash are accepted.
            for depth in range(1, 5):
                nested = os.path.join(
                    root, ".photo-trash", *[f"sub{i}" for i in range(depth - 1)], "x.jpg"
                )
                self.assertTrue(is_in_named_dir(nested, ".photo-trash"), msg=nested)

            # card_path_for must never escape the card root.
            card = os.path.join(root, "card")
            os.makedirs(card, exist_ok=True)
            for bad_rel in ("", "../escape.jpg", "../../etc/passwd", "/abs/path.jpg", "a/../../b.jpg"):
                with self.assertRaises(CardError):
                    card_path_for(card, bad_rel)
            safe = card_path_for(card, "DCIM/100D3500/DSC_0001.JPG")
            self.assertTrue(is_within(safe, card))


class DuplicateClusteringProperties(unittest.TestCase):
    def test_dhash_complete_linkage_clique_aspect_folder_and_permutation_invariants(self) -> None:
        rng = random.Random(201)
        # Explicit counterexamples that previously broke complete-linkage:
        # (a) aspect-ratio chaining (1.00 ~ 1.04 ~ 1.09 where |1.00 - 1.09| > 0.06)
        chain_aspect = [
            {"id": 1, "folder": "/a", "phash": "0000000000000000", "width": 1040, "height": 1000, "size": 1000, "status": "analyzed"},
            {"id": 2, "folder": "/a", "phash": "0000000000000000", "width": 1000, "height": 1000, "size": 1000, "status": "analyzed"},
            {"id": 3, "folder": "/a", "phash": "0000000000000000", "width": 1090, "height": 1000, "size": 1000, "status": "analyzed"},
        ]
        for g in group_duplicates(chain_aspect, threshold=0):
            for i in range(len(g.photos)):
                for j in range(i + 1, len(g.photos)):
                    self.assertTrue(_compatible(g.photos[i], g.photos[j]))

        # (b) empty-folder bridge between /a and /b
        folder_bridge = [
            {"id": 1, "folder": "",   "phash": "0000000000000000", "width": 1000, "height": 1000, "size": 1000, "status": "analyzed"},
            {"id": 2, "folder": "/a", "phash": "0000000000000000", "width": 1000, "height": 1000, "size": 1000, "status": "analyzed"},
            {"id": 3, "folder": "/b", "phash": "0000000000000000", "width": 1000, "height": 1000, "size": 1000, "status": "analyzed"},
        ]
        for g in group_duplicates(folder_bridge, threshold=0):
            for i in range(len(g.photos)):
                for j in range(i + 1, len(g.photos)):
                    self.assertTrue(_compatible(g.photos[i], g.photos[j]))

        # (c) 40 randomized stress trials checking clique, disjointness, keep_id, wasted_bytes, permutation invariance
        for _ in range(40):
            n = rng.randint(4, 25)
            base = rng.getrandbits(64)
            photos = []
            for i in range(n):
                flip = rng.choice([0, 1, 3, 7, 15, 0xFF, rng.getrandbits(16)])
                w = rng.choice([1000, 1040, 1080, 1120, 1500])
                photos.append({
                    "id": i + 1,
                    "folder": rng.choice(["/a", "/b"]),
                    "phash": f"{(base ^ flip):016x}",
                    "width": w,
                    "height": 1000,
                    "size": rng.randint(500, 50000),
                    "status": rng.choice(["analyzed", "pending"]),
                })
            thresh = rng.randint(0, 10)
            groups = group_duplicates(photos, threshold=thresh)

            seen_ids: set[int] = set()
            for g in groups:
                self.assertGreaterEqual(g.size, 2)
                ids = [p["id"] for p in g.photos]
                self.assertEqual(ids, sorted(ids))
                self.assertTrue(seen_ids.isdisjoint(ids))
                seen_ids.update(ids)
                self.assertIn(g.keep_id, ids)
                total_size = sum(p["size"] for p in g.photos)
                self.assertGreaterEqual(g.wasted_bytes, 0)
                self.assertLessEqual(g.wasted_bytes, total_size)
                for i in range(len(g.photos)):
                    for j in range(i + 1, len(g.photos)):
                        a, b = g.photos[i], g.photos[j]
                        dist = (int(a["phash"], 16) ^ int(b["phash"], 16)).bit_count()
                        self.assertLessEqual(dist, thresh)
                        self.assertTrue(_compatible(a, b))

            shuffled = list(photos)
            rng.shuffle(shuffled)
            groups_shuf = group_duplicates(shuffled, threshold=thresh)
            self.assertEqual(
                [([p["id"] for p in g.photos], g.keep_id) for g in groups],
                [([p["id"] for p in g.photos], g.keep_id) for g in groups_shuf],
            )

    def test_vector_duplicates_numpy_matches_pure_python_and_holds_clique(self) -> None:
        np_rng = np.random.default_rng(202)
        for _ in range(15):
            n = 35
            centers = np_rng.standard_normal((5, 64)).astype(np.float32)
            centers /= np.linalg.norm(centers, axis=1, keepdims=True)
            photos = []
            embs = {}
            for i in range(n):
                v = centers[i % 5] + np_rng.normal(0, 0.04, 64).astype(np.float32)
                v /= np.linalg.norm(v)
                photos.append({
                    "id": i + 1,
                    "folder": "/a" if i % 2 == 0 else "/b",
                    "width": 1000 + (i % 3) * 40,
                    "height": 1000,
                    "size": 1000 + i,
                    "status": "analyzed",
                })
                embs[i + 1] = v.tolist()
            thresh = 0.90
            fast_groups = group_duplicates_vector(photos, embs, min_similarity=thresh)
            with patch.dict(sys.modules, {"numpy": None}):
                py_groups = group_duplicates_vector(photos, embs, min_similarity=thresh)

            self.assertEqual(
                [[p["id"] for p in g.photos] for g in fast_groups],
                [[p["id"] for p in g.photos] for g in py_groups],
            )
            for g in fast_groups:
                for i in range(len(g.photos)):
                    for j in range(i + 1, len(g.photos)):
                        a, b = g.photos[i], g.photos[j]
                        self.assertTrue(_compatible(a, b))
                        dot = sum(x * y for x, y in zip(embs[a["id"]], embs[b["id"]]))
                        self.assertGreaterEqual(dot, thresh - 1e-6)


class EmbeddingAndClusteringProperties(unittest.TestCase):
    def test_cosine_metrics_never_match_nan_or_inf_and_stay_bounded(self) -> None:
        bad_vecs = [
            [float("nan"), 0.0],
            [float("inf"), 1.0],
            [float("-inf"), 1.0],
            [0.0, 0.0],
            [],
        ]
        unit = [1.0, 0.0]
        for bad in bad_vecs:
            d = cosine_distance(bad, unit)
            s = cosine_similarity(bad, unit)
            self.assertTrue(math.isfinite(d) and 0.0 <= d <= 2.0)
            self.assertTrue(math.isfinite(s) and -1.0 <= s <= 1.0)
            if bad and any(not math.isfinite(x) for x in bad):
                self.assertEqual(d, 1.0)
                self.assertEqual(s, 0.0)

        # batch_cosine_scores must reject NaN blobs cleanly.
        nan_blob = encode_embedding([float("nan"), 0.0])
        good_blob = encode_embedding([1.0, 0.0])
        hits = batch_cosine_scores([1.0, 0.0], [(1, nan_blob), (2, good_blob)], threshold=0.5)
        self.assertEqual([pid for _, pid in hits], [2])

    def test_dbscan_numpy_equals_pure_python_and_respects_min_samples(self) -> None:
        np_rng = np.random.default_rng(301)
        for _ in range(15):
            centers = np_rng.standard_normal((4, 32)).astype(np.float32)
            centers /= np.linalg.norm(centers, axis=1, keepdims=True)
            vecs = []
            for c in range(4):
                for _ in range(5):
                    v = centers[c] + np_rng.normal(0, 0.03, 32).astype(np.float32)
                    vecs.append(l2_normalize(v.tolist()))
            for _ in range(5):
                vecs.append(l2_normalize(np_rng.standard_normal(32).tolist()))

            labels_np = cluster_embeddings_dbscan(vecs, eps=0.30, min_samples=3)
            with patch("photo_reviewer.faces.np", None):
                labels_py = cluster_embeddings_dbscan(vecs, eps=0.30, min_samples=3)
            self.assertEqual(labels_np, labels_py)
            self.assertEqual(len(labels_np), len(vecs))
            counts: dict[int, int] = {}
            for lbl in labels_np:
                if lbl >= 0:
                    counts[lbl] = counts.get(lbl, 0) + 1
            for cid, cnt in counts.items():
                self.assertGreaterEqual(cnt, 3)

        # Round-trip encode/decode + centroid normalization.
        v = l2_normalize([3.0, 4.0, 0.0, 0.0])
        rt = decode_embedding(encode_embedding(v))
        self.assertAlmostEqual(sum(x * x for x in rt), 1.0, places=5)
        c = compute_centroid([v, v])
        self.assertIsNotNone(c)
        self.assertAlmostEqual(sum(x * x for x in c), 1.0, places=5)


class TripsAndHaversineProperties(unittest.TestCase):
    def test_haversine_metric_axioms(self) -> None:
        rng = random.Random(401)
        for _ in range(150):
            p = (rng.uniform(-89.9, 89.9), rng.uniform(-180.0, 180.0))
            q = (rng.uniform(-89.9, 89.9), rng.uniform(-180.0, 180.0))
            r = (rng.uniform(-89.9, 89.9), rng.uniform(-180.0, 180.0))
            self.assertAlmostEqual(haversine_km(*p, *p), 0.0, places=6)
            dpq = haversine_km(*p, *q)
            dqp = haversine_km(*q, *p)
            self.assertGreaterEqual(dpq, 0.0)
            self.assertLessEqual(dpq, 20020.0)
            self.assertAlmostEqual(dpq, dqp, places=6)
            # Triangle inequality
            self.assertLessEqual(haversine_km(*p, *r), dpq + haversine_km(*q, *r) + 1e-4)

    def test_trip_clustering_no_stale_gps_carryover_and_permutation_invariant(self) -> None:
        # Explicit counterexample: Trip 1 in Hangzhou, 15 days later Trip 2 starts
        # with an un-geotagged photo followed next day by Beijing photos.
        # Stale GPS from Trip 1 must NOT split Trip 2!
        photos = [
            {"id": 1, "captured_at": "2025-01-01 10:00:00", "exif": {"gps_lat": 30.25, "gps_lon": 120.15}, "location": "杭州", "score": 8.0},
            {"id": 2, "captured_at": "2025-01-01 12:00:00", "exif": {"gps_lat": 30.26, "gps_lon": 120.16}, "location": "杭州", "score": 7.5},
            {"id": 3, "captured_at": "2025-01-02 09:00:00", "exif": {"gps_lat": 30.27, "gps_lon": 120.17}, "location": "杭州", "score": 8.5},
            # Trip 2: starts 15 days later with NO GPS, then Beijing next day
            {"id": 4, "captured_at": "2025-01-20 08:00:00", "exif": {}, "location": "", "score": 7.0},
            {"id": 5, "captured_at": "2025-01-21 09:00:00", "exif": {"gps_lat": 39.90, "gps_lon": 116.40}, "location": "北京", "score": 8.8},
            {"id": 6, "captured_at": "2025-01-21 15:00:00", "exif": {"gps_lat": 39.91, "gps_lon": 116.41}, "location": "北京", "score": 8.2},
        ]
        trips = cluster_trips(photos, max_gap_days=3, min_photos=3, jump_split_km=250.0)
        self.assertEqual(len(trips), 2)
        self.assertEqual(trips[0]["photo_ids"], [4, 5, 6])
        self.assertEqual(trips[1]["photo_ids"], [1, 2, 3])

        # Randomized permutation & partition invariants
        rng = random.Random(402)
        for _ in range(25):
            sample = []
            for i in range(18):
                day = 1 + (i // 4) * rng.choice([1, 2, 6])
                sample.append({
                    "id": i + 1,
                    "captured_at": f"2025-06-{min(day, 28):02d} 10:{i:02d}:00",
                    "exif": {"gps_lat": 30.0 + (i % 4) * 0.02, "gps_lon": 120.0} if i % 3 else {},
                    "location": "杭州" if i % 3 else "",
                    "score": round(rng.uniform(5.0, 9.5), 1),
                    "favorite": i % 5 == 0,
                })
            t1 = cluster_trips(sample, min_photos=3)
            shuf = list(sample)
            rng.shuffle(shuf)
            t2 = cluster_trips(shuf, min_photos=3)
            self.assertEqual(
                [(t["id"], t["photo_ids"], t["highlight_ids"]) for t in t1],
                [(t["id"], t["photo_ids"], t["highlight_ids"]) for t in t2],
            )
            seen: set[int] = set()
            for t in t1:
                self.assertGreaterEqual(t["photo_count"], 3)
                self.assertEqual(len(t["photo_ids"]), t["photo_count"])
                self.assertTrue(seen.isdisjoint(t["photo_ids"]))
                seen.update(t["photo_ids"])
                self.assertLessEqual(t["start_date"], t["end_date"])
                self.assertGreaterEqual(t["days"], 1)
                self.assertLessEqual(len(t["highlight_ids"]), 16)
                self.assertTrue(set(t["highlight_ids"]).issubset(t["photo_ids"]))
                self.assertIn(t["cover_photo_id"], t["photo_ids"])


class DatabaseSecurityAndPromptProperties(unittest.TestCase):
    def test_db_stats_conservation_manual_location_and_sort_parity(self) -> None:
        rng = random.Random(501)
        with tempfile.TemporaryDirectory() as tmp:
            root = canonical_path(tmp)
            db = Database(os.path.join(root, "prop.db"))
            try:
                folder = os.path.join(root, "album")
                ids = []
                orig_path_by_id: dict[int, str] = {}
                for i in range(45):
                    p_path = os.path.join(folder, f"p_{i:02d}.jpg")
                    pid = db.upsert_photo({
                        "path": p_path,
                        "folder": folder,
                        "filename": rng.choice([f"a_{i}.jpg", f"B_{i}.jpg", f"img_{i:02d}.jpg"]),
                        "size": rng.choice([0, 500, 1200, 1200, 8000]),
                        "status": rng.choice(["analyzed", "pending", "error"]),
                        "score": None if i % 6 == 0 else round(rng.choice([4.5, 6.0, 7.5, 8.5, 9.0]), 1),
                        "favorite": 1 if i % 5 == 0 else 0,
                        "exif": (
                            {"datetime_original": f"202{rng.randint(1,5)}:0{rng.randint(1,9)}:1{rng.randint(0,9)} 08:00:0{rng.randint(0,9)}"}
                            if i % 4 != 0
                            else {}
                        ),
                        "location": "自动城市",
                    })
                    ids.append(pid)
                    orig_path_by_id[pid] = p_path

                # Randomized delete/restore transitions preserve stats conservation law.
                for _ in range(10):
                    victim = rng.choice(ids)
                    if rng.random() < 0.5:
                        db.mark_deleted([victim], {victim: os.path.join(folder, ".photo-trash", f"{victim}.jpg")})
                    else:
                        db.restore_deleted([victim], {victim: orig_path_by_id[victim]})
                    st = db.stats(folder)
                    self.assertEqual(st["total"], st["analyzed"] + st["pending"])
                    self.assertGreaterEqual(st["favorite"], 0)
                    self.assertLessEqual(st["favorite"], st["total"])
                    self.assertEqual(st["total"] + st["deleted"], len(ids))

                # Manual location immutability: once edited manually, neither
                # upsert_photo nor update_analysis may overwrite it.
                target_id = ids[0]
                target_row = db.get_photo(target_id)
                db.update_metadata(
                    target_id,
                    score=9.0,
                    dimensions={"technical": 9, "memory": 9, "uniqueness": 9},
                    tags=["海边"],
                    reason="手动评语",
                    title="手动标题",
                    location="用户自定义地点",
                )
                db.upsert_photo({
                    "path": target_row["path"],
                    "folder": folder,
                    "filename": target_row["filename"],
                    "status": "analyzed",
                    "location": "被覆盖的城市",
                })
                self.assertEqual(db.get_photo(target_id)["location"], "用户自定义地点")
                db.update_analysis(
                    target_id,
                    score=8.0,
                    tags=["天空"],
                    reason="模型评语",
                    model="m",
                    location="再次尝试覆盖",
                )
                self.assertEqual(db.get_photo(target_id)["location"], "用户自定义地点")

                # SQL ORDER BY vs Python sort_photos parity across all sort keys.
                for sort_key in ("score_desc", "score_asc", "filename", "size", "time_desc", "time_asc"):
                    sql_rows = db.list_photos(folder=folder, exclude_deleted=True, sort=sort_key, limit=200)
                    py_rows = sort_photos(list(sql_rows), sort_key)
                    if sort_key == "score_desc":
                        proj = lambda r: (r["score"] is None, -(r["score"] or 0), r["captured_at"] is None, r["captured_at"] or "")
                    elif sort_key == "score_asc":
                        proj = lambda r: (r["score"] is None, r["score"] or 0, r["captured_at"] is None, r["captured_at"] or "")
                    elif sort_key == "filename":
                        proj = lambda r: (r["filename"].lower(), r["captured_at"] is None, r["captured_at"] or "")
                    elif sort_key == "size":
                        proj = lambda r: (-(r["size"] or 0), r["captured_at"] is None, r["captured_at"] or "")
                    else:
                        proj = lambda r: (r["captured_at"] is None, r["captured_at"] or "")
                    self.assertEqual([proj(r) for r in sql_rows], [proj(r) for r in py_rows], msg=sort_key)
            finally:
                db.close()

    def test_hidden_folder_non_leakage_lan_guard_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = canonical_path(tmp)
            vis = os.path.join(root, "visible")
            hid = os.path.join(root, "secret")
            os.makedirs(vis)
            os.makedirs(hid)
            cfg = Config(
                data_dir=root,
                db_path=os.path.join(root, "sec.db"),
                api_key="sk-super-secret-llm-key",
                geocoding_api_key="amap-secret-geo-key",
                map_api_key="carto-secret-map-key",
                lan_readonly_pin="987654",
            )
            db = Database(cfg.db_path)
            try:
                db.upsert_photo({"path": os.path.join(vis, "v.jpg"), "folder": vis, "filename": "v.jpg", "status": "analyzed", "score": 8.0, "tags": ["公开"]})
                db.upsert_photo({"path": os.path.join(hid, "h.jpg"), "folder": hid, "filename": "h.jpg", "status": "analyzed", "score": 9.0, "tags": ["私密"]})
                app = create_app(cfg, db)
                client = app.test_client()

                # Hide secret folder and verify zero leakage across __all__ endpoints.
                self.assertEqual(client.post("/api/folders/hide", json={"folder": hid}).status_code, 200)
                self.assertNotIn(hid, client.get("/api/folders").get_json()["folders"])
                all_photos = client.get("/api/photos?folder=__all__").get_json()["photos"]
                self.assertEqual([p["filename"] for p in all_photos], ["v.jpg"])
                self.assertNotIn("私密", client.get("/api/tags?folder=__all__").get_json()["tags"])

                # Server-side secrets must be redacted on GET /api/config.
                cfg_body = client.get("/api/config").get_json()
                raw_dump = str(cfg_body)
                self.assertNotIn("sk-super-secret-llm-key", raw_dump)
                self.assertNotIn("amap-secret-geo-key", raw_dump)
                self.assertTrue(cfg_body.get("has_api_key"))
                self.assertTrue(cfg_body.get("has_geocoding_api_key"))

                # LAN readonly guard blocks unauthenticated GET (401) and ALL mutating
                # requests (403 even with valid PIN) from non-loopback clients.
                lan_env = {"REMOTE_ADDR": "192.168.1.88"}
                self.assertEqual(client.get("/api/folders", environ_base=lan_env).status_code, 401)
                self.assertEqual(
                    client.get("/api/folders", headers={"X-Lumina-Pin": "987654"}, environ_base=lan_env).status_code,
                    200,
                )
                for endpoint in ("/api/delete", "/api/config", "/api/folder/remove", "/api/trash/empty", "/api/export/originals"):
                    resp = client.post(
                        endpoint,
                        json={},
                        headers={"X-Lumina-Pin": "987654"},
                        environ_base=lan_env,
                    )
                    self.assertEqual(resp.status_code, 403, msg=f"LAN write not blocked on {endpoint}")
                for blocked_get in ("/api/dirs", "/api/config", "/api/folders/hidden"):
                    resp = client.get(
                        blocked_get,
                        headers={"X-Lumina-Pin": "987654"},
                        environ_base=lan_env,
                    )
                    self.assertEqual(resp.status_code, 403, msg=f"LAN blocked GET failed on {blocked_get}")
            finally:
                db.close()

    def test_every_frontend_save_ui_state_key_is_accepted_by_backend(self) -> None:
        import re

        repo = Path(__file__).resolve().parent.parent
        js_sources = [repo / "static" / "app.js", *sorted((repo / "static" / "js").glob("*.js"))]
        keys: set[str] = set()
        for p in js_sources:
            for m in re.finditer(r"saveUiState\(\s*\{\s*([a-zA-Z_][a-zA-Z0-9_]*)", p.read_text(encoding="utf-8")):
                keys.add(m.group(1))
        self.assertTrue(keys)

        sample_values = {
            "folder": "",
            "folder_history": [],
            "import_source": "",
            "dup_threshold": 6,
            "theme": "classic",
            "density": "comfortable",
            "view": "album",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = canonical_path(tmp)
            cfg = Config(data_dir=root, db_path=os.path.join(root, "uistate.db"))
            db = Database(cfg.db_path)
            try:
                client = create_app(cfg, db).test_client()
                for key in sorted(keys):
                    self.assertIn(key, sample_values, f"Unhandled saveUiState key: {key}")
                    resp = client.post("/api/ui-state", json={key: sample_values[key]})
                    self.assertEqual(resp.status_code, 200, f"POST /api/ui-state rejected key {key!r}: {resp.get_json()}")
            finally:
                db.close()

    def test_strip_json_format_idempotence(self) -> None:
        samples = [
            "",
            "你是一位摄影师，用简短温暖的话评价照片。",
            '只输出 JSON：{"score": 8, "tags": ["海边"]}',
            "评价风格：克制。\n\n输出格式要求：\n```json\n{\"title\": \"x\"}\n```",
        ]
        for s in samples:
            once = strip_json_format(s)
            twice = strip_json_format(once)
            self.assertEqual(once, twice)


if __name__ == "__main__":
    unittest.main()
