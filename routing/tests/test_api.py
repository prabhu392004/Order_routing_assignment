"""API integration tests covering endpoints, retries, concurrency, batching, and sample data."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from django.conf import settings
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from routing.data_loader import load_fleet_from_csv, load_orders_csv_safely
from routing.models import Assignment, Driver, Truck


@override_settings(AUTO_SEED_ON_STARTUP=False)
class OrderRoutingAPITests(TransactionTestCase):
    """End-to-end tests for all REST API endpoints and real-world behaviors."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        load_fleet_from_csv(data_dir=settings.DATA_DIR, reset=True)

    def _sample_order(self, **overrides):
        payload = {
            "order_id": "ORD-API-001",
            "customer": "Test Customer",
            "pickup_lat": 28.61,
            "pickup_lon": 77.21,
            "drop_lat": 28.70,
            "drop_lon": 77.10,
            "weight_kg": 400,
            "volume_m3": 2.0,
            "temp_controlled": False,
            "hazmat": False,
            "priority": "standard",
        }
        payload.update(overrides)
        return payload

    def test_health_and_fleet_endpoints(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")
        self.assertEqual(health.json()["drivers_total"], 30)
        self.assertEqual(health.json()["trucks_total"], 32)

        all_drivers = self.client.get("/drivers")
        self.assertEqual(all_drivers.status_code, 200)
        self.assertEqual(len(all_drivers.json()), 30)

        avail_drivers = self.client.get("/drivers?available=true")
        self.assertEqual(avail_drivers.status_code, 200)
        # D001 and D002 are off duty
        self.assertEqual(len(avail_drivers.json()), 28)

        avail_trucks = self.client.get("/trucks?available=true")
        self.assertEqual(avail_trucks.status_code, 200)
        # T004 and T011 are in maintenance
        self.assertEqual(len(avail_trucks.json()), 30)

    def test_route_retry_idempotency_and_conflict(self):
        order = self._sample_order(order_id="ORD-RETRY-1")
        r1 = self.client.post("/orders/route", order, format="json")
        self.assertEqual(r1.status_code, 201)
        data1 = r1.json()
        self.assertTrue(data1["routed"])
        self.assertFalse(data1["idempotent_replay"])

        # Same payload retry returns 200 with identical assignment & no extra reservation
        r2 = self.client.post("/orders/route", order, format="json")
        self.assertEqual(r2.status_code, 200)
        data2 = r2.json()
        self.assertTrue(data2["idempotent_replay"])
        self.assertEqual(data2["driver"]["driver_id"], data1["driver"]["driver_id"])
        self.assertEqual(data2["truck"]["truck_id"], data1["truck"]["truck_id"])
        self.assertEqual(Assignment.objects.filter(status="assigned").count(), 1)

        # Different payload with same order_id returns 409 Conflict
        modified = self._sample_order(order_id="ORD-RETRY-1", weight_kg=500)
        r3 = self.client.post("/orders/route", modified, format="json")
        self.assertEqual(r3.status_code, 409)

    def test_cancel_and_reroute_flow(self):
        order = self._sample_order(order_id="ORD-CANCEL-1")
        r1 = self.client.post("/orders/route", order, format="json")
        self.assertEqual(r1.status_code, 201)
        driver_id = r1.json()["driver"]["driver_id"]
        truck_id = r1.json()["truck"]["truck_id"]

        self.assertTrue(Driver.objects.get(pk=driver_id).is_assigned)
        self.assertTrue(Truck.objects.get(pk=truck_id).is_assigned)

        get_res = self.client.get("/assignments/ORD-CANCEL-1")
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()["status"], "assigned")

        del_res = self.client.delete("/assignments/ORD-CANCEL-1")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["status"], "cancelled")
        self.assertFalse(Driver.objects.get(pk=driver_id).is_assigned)
        self.assertFalse(Truck.objects.get(pk=truck_id).is_assigned)

        # Cannot complete a cancelled assignment
        comp_res = self.client.post("/assignments/ORD-CANCEL-1/complete")
        self.assertEqual(comp_res.status_code, 409)

        # Can re-route after cancellation
        r2 = self.client.post("/orders/route", order, format="json")
        self.assertEqual(r2.status_code, 201)

    def test_complete_assignment_frees_fleet_and_adds_hours_once(self):
        order = self._sample_order(order_id="ORD-DONE-1")
        r1 = self.client.post("/orders/route", order, format="json")
        self.assertEqual(r1.status_code, 201)
        driver_id = r1.json()["driver"]["driver_id"]
        truck_id = r1.json()["truck"]["truck_id"]
        est_hours = r1.json()["estimated_hours"]
        before_hours = Driver.objects.get(pk=driver_id).hours_driven_today

        c1 = self.client.post("/assignments/ORD-DONE-1/complete")
        self.assertEqual(c1.status_code, 200)
        self.assertFalse(c1.json()["already_completed"])
        self.assertFalse(Driver.objects.get(pk=driver_id).is_assigned)
        self.assertFalse(Truck.objects.get(pk=truck_id).is_assigned)
        after_hours = Driver.objects.get(pk=driver_id).hours_driven_today
        self.assertAlmostEqual(after_hours, before_hours + est_hours, places=3)

        # Retrying complete does not double-add hours
        c2 = self.client.post("/assignments/ORD-DONE-1/complete")
        self.assertEqual(c2.status_code, 200)
        self.assertTrue(c2.json()["already_completed"])
        self.assertAlmostEqual(
            Driver.objects.get(pk=driver_id).hours_driven_today, after_hours, places=3
        )

        # Cannot cancel completed assignment
        d_res = self.client.delete("/assignments/ORD-DONE-1")
        self.assertEqual(d_res.status_code, 409)

    def test_bad_input_validation_returns_400(self):
        bad_cases = [
            self._sample_order(weight_kg=0),
            self._sample_order(volume_m3=-1),
            self._sample_order(priority="overnight"),
            self._sample_order(pickup_lat=95.0),
            self._sample_order(drop_lon=200.0),
            self._sample_order(pickup_lat=True),
            {k: v for k, v in self._sample_order().items() if k != "weight_kg"},
        ]
        for payload in bad_cases:
            res = self.client.post("/orders/route", payload, format="json")
            self.assertEqual(res.status_code, 400, msg=f"Failed for {payload}")

    def test_unroutable_order_returns_422_with_rule_reasons(self):
        # 9000 kg exceeds max truck capacity (7000 kg)
        res = self.client.post(
            "/orders/route",
            self._sample_order(order_id="ORD-HEAVY", weight_kg=9000, volume_m3=30.0),
            format="json",
        )
        self.assertEqual(res.status_code, 422)
        body = res.json()
        self.assertFalse(body["routed"])
        self.assertEqual(body["blocked_by"][0]["rule"], "RULE_2_CAPACITY")

        # Bombay temp+hazmat order (O0027) fails because BOM lacks hazmat+HMV driver
        res2 = self.client.post(
            "/orders/route",
            self._sample_order(
                order_id="O0027",
                pickup_lat=19.07,
                pickup_lon=72.88,
                drop_lat=19.20,
                drop_lon=72.90,
                weight_kg=500,
                volume_m3=2.0,
                temp_controlled=True,
                hazmat=True,
                priority="express",
            ),
            format="json",
        )
        self.assertEqual(res2.status_code, 422)
        self.assertFalse(res2.json()["routed"])
        self.assertTrue(len(res2.json()["blocked_by"]) >= 1)

    def test_batch_prioritizes_express_and_scarce_orders(self):
        # Put non-T023 large BLR trucks into maintenance so both orders contend for T023
        Truck.objects.filter(truck_id__in=["T021", "T022", "T024"]).update(
            status="maintenance"
        )
        # Put standard dry order first, express reefer second -> express reefer must win T023!
        std_light = self._sample_order(
            order_id="BATCH-STD",
            pickup_lat=12.97,
            pickup_lon=77.59,
            drop_lat=13.05,
            drop_lon=77.65,
            weight_kg=2500,
            volume_m3=15.0,
            temp_controlled=False,
            hazmat=False,
            priority="standard",
        )
        exp_reefer = self._sample_order(
            order_id="BATCH-EXP-REEF",
            pickup_lat=12.97,
            pickup_lon=77.59,
            drop_lat=13.05,
            drop_lon=77.65,
            weight_kg=2500,
            volume_m3=15.0,
            temp_controlled=True,
            hazmat=False,
            priority="express",
        )
        bad_item = self._sample_order(order_id="BATCH-BAD", weight_kg=0)

        res = self.client.post(
            "/orders/route-batch",
            [std_light, exp_reefer, bad_item],
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["processing_order"], ["BATCH-EXP-REEF", "BATCH-STD"])
        self.assertEqual(body["summary"]["routed"], 1)
        self.assertEqual(body["summary"]["unroutable"], 1)
        self.assertEqual(body["summary"]["invalid"], 1)
        # Express reefer won T023
        by_id = {r["order_id"]: r for r in body["results"]}
        self.assertTrue(by_id["BATCH-EXP-REEF"]["routed"])
        self.assertEqual(by_id["BATCH-EXP-REEF"]["truck"]["truck_id"], "T023")
        self.assertFalse(by_id["BATCH-STD"]["routed"])

    def test_concurrent_requests_never_double_book_driver_or_truck(self):
        def route_one(idx: int):
            c = APIClient()
            return c.post(
                "/orders/route",
                self._sample_order(
                    order_id=f"CONC-{idx}",
                    pickup_lat=17.39,
                    pickup_lon=78.49,
                    drop_lat=17.45,
                    drop_lon=78.52,
                    weight_kg=500,
                    volume_m3=2.0,
                ),
                format="json",
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(route_one, range(6)))

        routed_responses = [r.json() for r in responses if r.status_code == 201]
        self.assertGreaterEqual(len(routed_responses), 4)
        assigned_drivers = [r["driver"]["driver_id"] for r in routed_responses]
        assigned_trucks = [r["truck"]["truck_id"] for r in routed_responses]
        self.assertEqual(len(assigned_drivers), len(set(assigned_drivers)))
        self.assertEqual(len(assigned_trucks), len(set(assigned_trucks)))

    def test_sample_orders_csv_end_to_end(self):
        orders_path = Path(settings.DATA_DIR) / "orders.csv"
        valid_orders, rejected = load_orders_csv_safely(orders_path)
        # O0028 (weight 0) and duplicate O0001 should be quarantined
        self.assertEqual(len(rejected), 2)

        res = self.client.post("/orders/route-batch", valid_orders, format="json")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        by_id = {r["order_id"]: r for r in body["results"]}
        for impossible_id in ("O0020", "O0026", "O0027", "O0029"):
            self.assertFalse(
                by_id[impossible_id]["routed"],
                msg=f"{impossible_id} should be unroutable",
            )
