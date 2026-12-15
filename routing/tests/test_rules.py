"""Unit tests for the 8 hard routing rules, scoring, and CSV defensive loading."""

from pathlib import Path
import tempfile

from django.test import TestCase, override_settings

from routing.data_loader import load_fleet_from_csv, load_orders_csv_safely
from routing.models import Driver, Truck
from routing.services.geo import estimate_trip, haversine_km
from routing.services.rules import evaluate_order_candidates
from routing.services.scoring import select_best_pair


def _base_order(**overrides):
    order = {
        "order_id": "ORD-TEST-1",
        "customer": "Acme",
        "pickup_lat": 28.61,
        "pickup_lon": 77.21,
        "drop_lat": 28.70,
        "drop_lon": 77.10,
        "weight_kg": 400.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    order.update(overrides)
    return order


@override_settings(AUTO_SEED_ON_STARTUP=False)
class HardRulesTests(TestCase):
    """Explicit tests covering each of the 8 hard routing rules."""

    def _make_driver(self, **overrides):
        defaults = {
            "driver_id": "D1",
            "name": "Driver One",
            "licence_class": "LMV",
            "hazmat_certified": False,
            "depot": "DEL",
            "hours_driven_today": 0.0,
            "on_duty": True,
            "rating": 4.2,
            "is_assigned": False,
        }
        defaults.update(overrides)
        return Driver.objects.create(**defaults)

    def _make_truck(self, **overrides):
        defaults = {
            "truck_id": "T1",
            "truck_type": "mini",
            "capacity_kg": 750.0,
            "capacity_m3": 4.0,
            "gvw_kg": 1800.0,
            "refrigerated": False,
            "hazmat_approved": False,
            "depot": "DEL",
            "status": "available",
            "is_assigned": False,
        }
        defaults.update(overrides)
        return Truck.objects.create(**defaults)

    def test_rule_1_availability_blocks_off_duty_maintenance_and_assigned(self):
        d_off = self._make_driver(driver_id="D_OFF", on_duty=False)
        d_busy = self._make_driver(driver_id="D_BUSY", is_assigned=True)
        t_maint = self._make_truck(truck_id="T_MAINT", status="maintenance")
        t_busy = self._make_truck(truck_id="T_BUSY", is_assigned=True)

        candidates, blocked = evaluate_order_candidates(
            _base_order(), [d_off, d_busy], [t_maint, t_busy]
        )
        self.assertEqual(candidates, [])
        rules = {b["rule"] for b in blocked}
        self.assertIn("RULE_1_AVAILABILITY", rules)

    def test_rule_2_capacity_kg_and_m3(self):
        driver = self._make_driver()
        small_truck = self._make_truck(capacity_kg=500.0, capacity_m3=5.0)

        # Exceeds weight
        c1, b1 = evaluate_order_candidates(
            _base_order(weight_kg=600.0, volume_m3=2.0), [driver], [small_truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_2_CAPACITY")

        # Exceeds volume
        c2, b2 = evaluate_order_candidates(
            _base_order(weight_kg=400.0, volume_m3=6.0), [driver], [small_truck]
        )
        self.assertEqual(c2, [])
        self.assertEqual(b2[0]["rule"], "RULE_2_CAPACITY")

    def test_rule_3_temp_controlled_requires_refrigerated_truck(self):
        driver = self._make_driver()
        dry_truck = self._make_truck(refrigerated=False)

        c1, b1 = evaluate_order_candidates(
            _base_order(temp_controlled=True), [driver], [dry_truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_3_REFRIGERATION")

        reefer = self._make_truck(truck_id="T_REEF", refrigerated=True)
        c2, b2 = evaluate_order_candidates(
            _base_order(temp_controlled=True), [driver], [dry_truck, reefer]
        )
        self.assertEqual(len(c2), 1)
        self.assertEqual(c2[0].truck.truck_id, "T_REEF")
        self.assertEqual(b2, [])

    def test_rule_4_hazmat_requires_both_truck_and_driver(self):
        non_haz_driver = self._make_driver(driver_id="D_NO", hazmat_certified=False)
        haz_driver = self._make_driver(driver_id="D_YES", hazmat_certified=True)
        non_haz_truck = self._make_truck(truck_id="T_NO", hazmat_approved=False)
        haz_truck = self._make_truck(truck_id="T_YES", hazmat_approved=True)

        # Missing hazmat driver
        c1, b1 = evaluate_order_candidates(
            _base_order(hazmat=True), [non_haz_driver], [haz_truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_4_HAZMAT")

        # Missing hazmat truck
        c2, b2 = evaluate_order_candidates(
            _base_order(hazmat=True), [haz_driver], [non_haz_truck]
        )
        self.assertEqual(c2, [])
        self.assertEqual(b2[0]["rule"], "RULE_4_HAZMAT")

        # Both satisfied
        c3, _ = evaluate_order_candidates(
            _base_order(hazmat=True), [haz_driver], [haz_truck]
        )
        self.assertEqual(len(c3), 1)

    def test_rule_5_gvw_above_7500_requires_hmv_licence(self):
        lmv_driver = self._make_driver(driver_id="D_LMV", licence_class="LMV")
        heavy_truck = self._make_truck(
            truck_id="T_HV", capacity_kg=7000, capacity_m3=38.0, gvw_kg=12000
        )

        c1, b1 = evaluate_order_candidates(
            _base_order(), [lmv_driver], [heavy_truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_5_HMV_LICENCE")

        hmv_driver = self._make_driver(driver_id="D_HMV", licence_class="HMV")
        c2, _ = evaluate_order_candidates(
            _base_order(), [lmv_driver, hmv_driver], [heavy_truck]
        )
        self.assertEqual(len(c2), 1)
        self.assertEqual(c2[0].driver.driver_id, "D_HMV")

    def test_rule_6_same_depot_required(self):
        bom_driver = self._make_driver(driver_id="D_BOM", depot="BOM")
        del_truck = self._make_truck(truck_id="T_DEL", depot="DEL")

        c1, b1 = evaluate_order_candidates(
            _base_order(pickup_lat=28.61, pickup_lon=77.21), [bom_driver], [del_truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_1_AVAILABILITY")

    def test_rule_7_driver_9_hour_daily_limit(self):
        tired_driver = self._make_driver(hours_driven_today=8.5)
        truck = self._make_truck()
        # Any non-zero distance adds > 0 driving hours + 0.5h handling > 9.0h
        c1, b1 = evaluate_order_candidates(_base_order(), [tired_driver], [truck])
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_7_DRIVER_HOURS")

        # HYD -> DEL long haul (~1255 km -> >31h)
        fresh_hyd_driver = self._make_driver(
            driver_id="D_HYD", depot="HYD", hours_driven_today=0.0
        )
        hyd_truck = self._make_truck(truck_id="T_HYD", depot="HYD")
        c2, b2 = evaluate_order_candidates(
            _base_order(
                pickup_lat=17.39, pickup_lon=78.49, drop_lat=28.61, drop_lon=77.21
            ),
            [fresh_hyd_driver],
            [hyd_truck],
        )
        self.assertEqual(c2, [])
        self.assertEqual(b2[0]["rule"], "RULE_7_DRIVER_HOURS")

    def test_rule_8_pickup_within_100km_of_depot(self):
        driver = self._make_driver()
        truck = self._make_truck()
        # Jaipur (~26.91, 75.78) is > 230 km from DEL and > 500 km from others
        c1, b1 = evaluate_order_candidates(
            _base_order(pickup_lat=26.9124, pickup_lon=75.7873), [driver], [truck]
        )
        self.assertEqual(c1, [])
        self.assertEqual(b1[0]["rule"], "RULE_8_PICKUP_DISTANCE")


@override_settings(AUTO_SEED_ON_STARTUP=False)
class ScoringAndGeoTests(TestCase):
    """Tests for geo calculation, scoring preferences, and CSV sanitization."""

    def test_haversine_and_trip_estimate(self):
        dist = haversine_km(28.61, 77.21, 28.61, 77.21)
        self.assertAlmostEqual(dist, 0.0, places=5)
        d2p, p2d, total, hours = estimate_trip("DEL", 28.61, 77.21, 28.97, 77.21)
        self.assertAlmostEqual(d2p, 0.0, places=3)
        self.assertAlmostEqual(total, p2d, places=3)
        self.assertAlmostEqual(hours, total / 40.0 + 0.5, places=4)

    def test_scoring_prefers_right_sized_truck_and_conserves_specialists(self):
        lmv_std = Driver.objects.create(
            driver_id="D_LMV",
            name="Std LMV",
            licence_class="LMV",
            hazmat_certified=False,
            depot="DEL",
            hours_driven_today=1.0,
            on_duty=True,
            rating=4.2,
        )
        hmv_haz = Driver.objects.create(
            driver_id="D_HMV_HAZ",
            name="Specialist",
            licence_class="HMV",
            hazmat_certified=True,
            depot="DEL",
            hours_driven_today=1.0,
            on_duty=True,
            rating=4.3,
        )
        mini = Truck.objects.create(
            truck_id="T_MINI",
            truck_type="mini",
            capacity_kg=750,
            capacity_m3=4.0,
            gvw_kg=1800,
            refrigerated=False,
            hazmat_approved=False,
            depot="DEL",
            status="available",
        )
        big_reefer_haz = Truck.objects.create(
            truck_id="T_BIG",
            truck_type="reefer_hv",
            capacity_kg=6000,
            capacity_m3=30.0,
            gvw_kg=11000,
            refrigerated=True,
            hazmat_approved=True,
            depot="DEL",
            status="available",
        )
        order = _base_order(weight_kg=300, volume_m3=1.5, priority="standard")
        candidates, _ = evaluate_order_candidates(
            order, [lmv_std, hmv_haz], [mini, big_reefer_haz]
        )
        best = select_best_pair(candidates, order)
        self.assertEqual(best.candidate.truck.truck_id, "T_MINI")
        self.assertEqual(best.candidate.driver.driver_id, "D_LMV")

    def test_scoring_express_prefers_higher_rated_driver(self):
        d_low = Driver.objects.create(
            driver_id="D_LOW",
            name="Low",
            licence_class="LMV",
            hazmat_certified=False,
            depot="DEL",
            hours_driven_today=1.0,
            on_duty=True,
            rating=3.6,
        )
        d_high = Driver.objects.create(
            driver_id="D_HIGH",
            name="High",
            licence_class="LMV",
            hazmat_certified=False,
            depot="DEL",
            hours_driven_today=1.0,
            on_duty=True,
            rating=4.9,
        )
        mini = Truck.objects.create(
            truck_id="T_MINI",
            truck_type="mini",
            capacity_kg=750,
            capacity_m3=4.0,
            gvw_kg=1800,
            refrigerated=False,
            hazmat_approved=False,
            depot="DEL",
            status="available",
        )
        order = _base_order(priority="express")
        candidates, _ = evaluate_order_candidates(order, [d_low, d_high], [mini])
        best = select_best_pair(candidates, order)
        self.assertEqual(best.candidate.driver.driver_id, "D_HIGH")

    def test_defensive_csv_loader_quarantines_bad_rows(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            (tmp / "drivers.csv").write_text(
                "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating\n"
                "D1,Alice,LMV,false,DEL,1.0,true,4.5\n"
                "D2,BadDepot,LMV,false,XYZ,1.0,true,4.5\n"
                "D1,Duplicate,LMV,false,DEL,1.0,true,4.5\n",
                encoding="utf-8",
            )
            (tmp / "trucks.csv").write_text(
                "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status\n"
                "T1,mini,750,4.0,1800,false,false,DEL,available\n"
                "T2,mini,-10,4.0,1800,false,false,DEL,available\n",
                encoding="utf-8",
            )
            (tmp / "orders.csv").write_text(
                "order_id,customer,pickup_lat,pickup_lon,drop_lat,drop_lon,weight_kg,volume_m3,temp_controlled,hazmat,priority\n"
                "O1,C1,28.61,77.21,28.7,77.1,200,1.0,false,false,standard\n"
                "O2,C2,28.61,77.21,28.7,77.1,0,0.0,false,false,standard\n"
                "O1,C3,28.61,77.21,28.7,77.1,300,1.5,false,false,standard\n",
                encoding="utf-8",
            )
            report = load_fleet_from_csv(data_dir=tmp, reset=True)
            self.assertEqual(report.drivers_loaded, 1)
            self.assertEqual(len(report.rejected_drivers), 2)
            self.assertEqual(report.trucks_loaded, 1)
            self.assertEqual(len(report.rejected_trucks), 1)

            valid_orders, rejected_orders = load_orders_csv_safely(tmp / "orders.csv")
            self.assertEqual(len(valid_orders), 1)
            self.assertEqual(len(rejected_orders), 2)
