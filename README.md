# Order Routing API

A RESTful dispatch service built with **Django** and **Django REST Framework** that routes delivery orders to the best valid `(driver, truck)` pair across four depots (`DEL`, `BOM`, `BLR`, `HYD`)—or explains clearly which rules blocked the assignment.

---

## Table of Contents

1. [Setup & Running](#setup--running)
2. [Running Tests](#running-tests)
3. [API Endpoints & Examples](#api-endpoints--examples)
4. [Routing Rules & Scoring Function](#routing-rules--scoring-function)
5. [Real-World Behaviour (Part C)](#real-world-behaviour-part-c)
6. [Assumptions](#assumptions)
7. [What I Would Do Next](#what-i-would-do-next)

---

## Setup & Running

### Prerequisites

- Python 3.11+ (verified on Python 3.14)
- `Django`, `djangorestframework`, `pytest` (listed in `requirements.txt`)

### Install & Start

```bash
# 1. Create and activate a virtual environment (recommended)
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run database migrations
python manage.py migrate

# 4. (Optional) Explicitly load/reset CSV fleet data from data/
python manage.py load_seed_data --reset

# 5. Start the API server
python manage.py runserver 8000
```

> **Note:** On first API request, if the `Driver` and `Truck` tables are empty and `AUTO_SEED_ON_STARTUP = True`, the service automatically loads `data/drivers.csv` and `data/trucks.csv` cleanly.

---

## Running Tests

Run the full automated suite with one command using either Django's test runner or `pytest`:

```bash
python manage.py test
```

or:

```bash
pytest -v
```

---

## API Endpoints & Examples

### 1. `GET /health`

Check service status and loaded fleet counts.

```bash
curl http://127.0.0.1:8000/health
```

```json
{
  "status": "ok",
  "drivers_total": 30,
  "trucks_total": 32,
  "open_assignments": 0
}
```

### 2. `GET /drivers` and `GET /trucks`

List fleet state. Supports `?available=true|false` and `?depot=DEL|BOM|BLR|HYD`.

```bash
curl "http://127.0.0.1:8000/drivers?available=true&depot=DEL"
curl "http://127.0.0.1:8000/trucks?available=true"
```

### 3. `POST /orders/route`

Route a single order. Returns:
- `201 Created` when newly routed
- `200 OK` with `"idempotent_replay": true` when retried with an identical payload
- `409 Conflict` when retried with the same `order_id` but a modified payload
- `422 Unprocessable Entity` when input is valid but no `(driver, truck)` pair satisfies all 8 hard rules
- `400 Bad Request` for invalid input

```bash
curl -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0007",
    "customer": "Customer 15",
    "pickup_lat": 28.5355,
    "pickup_lon": 77.2173,
    "drop_lat": 29.0749,
    "drop_lon": 76.5703,
    "weight_kg": 772,
    "volume_m3": 5.0,
    "temp_controlled": false,
    "hazmat": false,
    "priority": "express"
  }'
```

**Unroutable example (`422 Unprocessable Entity`):**

```json
{
  "order_id": "O0026",
  "routed": false,
  "reason": "No available truck at DEL can fit 9000.0 kg / 30.0 m3 (max available: 7000.0 kg, 38.0 m3).",
  "blocked_by": [
    {
      "rule": "RULE_2_CAPACITY",
      "depot": "DEL",
      "message": "No available truck at DEL can fit 9000.0 kg / 30.0 m3 (max available: 7000.0 kg, 38.0 m3)."
    }
  ]
}
```

### 4. `POST /orders/route-batch`

Route a list of orders in one call (accepts either a JSON array `[...]` or `{"orders": [...]}`).

```bash
curl -X POST http://127.0.0.1:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '[
    {
      "order_id": "B001",
      "pickup_lat": 12.9959,
      "pickup_lon": 77.5678,
      "drop_lat": 12.85,
      "drop_lon": 77.65,
      "weight_kg": 200,
      "volume_m3": 1.0,
      "temp_controlled": false,
      "hazmat": false,
      "priority": "standard"
    },
    {
      "order_id": "B002",
      "pickup_lat": 12.8288,
      "pickup_lon": 77.5204,
      "drop_lat": 12.90,
      "drop_lon": 77.58,
      "weight_kg": 66,
      "volume_m3": 0.3,
      "temp_controlled": false,
      "hazmat": true,
      "priority": "express"
    }
  ]'
```

### 5. `GET /assignments` and `GET /assignments/{order_id}`

Inspect all assignments (optionally `?status=assigned|completed|cancelled`) or a single assignment by `order_id`.

```bash
curl http://127.0.0.1:8000/assignments
curl http://127.0.0.1:8000/assignments/O0007
```

### 6. `DELETE /assignments/{order_id}`

Cancel an open assignment and immediately free both the driver and the truck. Returns `409 Conflict` if already completed.

```bash
curl -X DELETE http://127.0.0.1:8000/assignments/O0007
```

### 7. `POST /assignments/{order_id}/complete`

Mark an assignment as delivered, free the truck and driver, and add `estimated_hours` to the driver's `hours_driven_today`. Idempotent on retry (does not double-add hours).

```bash
curl -X POST http://127.0.0.1:8000/assignments/O0007/complete
```

---

## Routing Rules & Scoring Function

### Hard Rules (`routing/services/rules.py`)

Every candidate `(driver, truck)` pair must satisfy all 8 rules:
1. Truck `status == "available"`, driver `on_duty == True`, and neither is currently assigned to an open order.
2. `truck.capacity_kg >= order.weight_kg` and `truck.capacity_m3 >= order.volume_m3`.
3. `order.temp_controlled == True` requires `truck.refrigerated == True`.
4. `order.hazmat == True` requires `truck.hazmat_approved == True` and `driver.hazmat_certified == True`.
5. `truck.gvw_kg > 7500` requires `driver.licence_class == "HMV"`.
6. `driver.depot == truck.depot`.
7. `driver.hours_driven_today + ((depot_to_pickup_km + pickup_to_drop_km) / 40 + 0.5) <= 9.0` (using WGS84 Haversine distance).
8. `depot_to_pickup_km <= 100.0`.

### Scoring Rule (`routing/services/scoring.py`)

When multiple valid pairs exist, the engine minimizes a transparent **penalty score** (lower is better):

$$\text{score} = P_{\text{waste}} + P_{\text{reefer}} + P_{\text{hazmat\_truck}} + P_{\text{hazmat\_driver}} + P_{\text{hmv}} + P_{\text{rating}} + P_{\text{deadhead}} + P_{\text{hours}}$$

| Component | Formula / Penalty | Why a dispatcher wants this |
|---|---|---|
| **Capacity waste** | $\frac{\text{unused\_kg\_ratio} + \text{unused\_m3\_ratio}}{2} \times 40$ | Avoids sending a 20ft/7t truck for a 150 kg parcel when a `mini` or `lcv` fits. |
| **Unneeded reefer** | `+15.0` if refrigerated truck used for non-temp order | Preserves scarce refrigerated capacity for cold-chain orders. |
| **Unneeded hazmat truck** | `+10.0` if hazmat truck used for non-hazmat order | Saves hazmat-approved trucks for hazmat cargo. |
| **Unneeded hazmat driver** | `+12.0` if hazmat driver used for non-hazmat order | Keeps hazmat-certified drivers free for hazmat orders. |
| **Unneeded HMV licence** | `+8.0` if `HMV` driver paired with `gvw_kg <= 7500` truck | Saves `HMV` drivers for heavy trucks (`20ft`, `reefer_hv`). |
| **Driver rating** | `(5.0 - rating) × 15.0` (express) / `× 4.0` (standard) | Express orders strongly prefer the highest-rated available drivers. |
| **Deadhead distance** | `depot_to_pickup_km × 0.15` | Prefers closer depots when multiple depots are within 100 km. |
| **Hours utilization** | `(projected_hours / 9.0) × 5.0` | Balances shift load and preserves buffer for traffic delays. |

Deterministic tie-breakers: lowest `depot_to_pickup_km`, highest `rating`, `truck_id`, `driver_id`.

---

## Real-World Behaviour (Part C)

1. **Repeated calls (Idempotency):**
   Each `Assignment` stores a canonical SHA-256 `request_hash` of the order payload. Retrying `POST /orders/route` with the same `order_id` and identical payload returns the existing assignment (`200 OK`, `idempotent_replay: true`) without reserving a second driver or truck. Retrying with the same `order_id` but *different* payload returns `409 Conflict`. Likewise, retrying `POST /assignments/{order_id}/complete` or `DELETE /assignments/{order_id}` is idempotent and will not double-add hours.

2. **Two requests at once (Concurrency):**
   All routing, cancellation, and completion mutations run inside `transaction.atomic()` with `select_for_update()`, serialized cleanly on SQLite via an in-process `threading.RLock()` (avoiding SQLite `database is locked` errors under multi-threaded load), and backed by database-level partial `UniqueConstraint`s (`unique_active_driver_assignment`, `unique_active_truck_assignment`) so two concurrent requests can never double-book a driver or truck.

3. **Batch ordering (`POST /orders/route-batch`):**
   Orders in a batch are sorted before routing by:
   1. `priority == "express"` before `"standard"`
   2. Most constrained capabilities first (`hazmat + temp_controlled` → `hazmat` → `temp_controlled` → unconstrained)
   3. Heaviest / largest volume first (hardest to fit)
   4. Original caller index (deterministic tie-breaker)
   
   This prevents unconstrained standard orders from consuming scarce `reefer_hv` trucks or `HMV + hazmat` drivers needed by urgent/specialized orders in the same batch. Invalid items in a batch are reported inline (`status: "invalid"`) without failing valid orders.

4. **Bad input validation:**
   `OrderInputSerializer` enforces strict types and bounds (`weight_kg > 0`, `volume_m3 > 0`, latitude `[-90, 90]`, longitude `[-180, 180]`, rejecting `NaN`/`Inf` and booleans on numeric fields, `priority` in `{"standard", "express"}`), returning `400 Bad Request` with field-level details.

5. **Untrusted CSV data (`routing/data_loader.py`):**
   Inspecting `data/orders.csv` reveals intentional data issues:
   - `O0001` appears **twice** (BOM `temp_controlled=true` at top, DEL `false` at bottom).
   - `O0028` has `weight_kg = 0, volume_m3 = 0.0`.
   - `O0020` requires `39.7 m3` (exceeds `20ft` max `38.0 m3`).
   - `O0026` requires `9000 kg` (exceeds max `7000 kg`).
   - `O0027` at `BOM` requires both `temp_controlled` + `hazmat` (requiring `T016` `reefer_hv` at 11,000 kg GVW, hence an `HMV + hazmat` driver, which `BOM` lacks).
   - `O0029` is `HYD -> DEL` (~1,255 km, ~31.9 hours > 9h limit).
   - `drivers.csv` has off-duty drivers (`D001`, `D002`), duplicate person names (`Pradeep Kumar`, `Pradeep Naik`, `Imran Yadav`, `Sunil Singh`) with distinct `driver_id`s, and `8.5h` drivers with only 0.5h left.
   - `trucks.csv` has `maintenance` trucks (`T004`, `T011`).

   `load_fleet_from_csv()` and `load_orders_csv_safely()` validate every row, deduplicate IDs, quarantine invalid rows with line numbers and reasons instead of crashing, and key drivers strictly by `driver_id`.

6. **Service restarts:**
   State (`Driver`, `Truck`, `Assignment`) is persisted in **SQLite (`db.sqlite3`)**, not only in memory, so open assignments, `is_assigned` flags, and `hours_driven_today` survive service restarts.

---

## Assumptions

- **Depot coordinates:** Inferred from city centres and confirmed against `data/orders.csv` (`O0026`, `O0027`, `O0028`, `O0029`):
  - `DEL` (Delhi): `(28.61, 77.21)`
  - `BOM` (Mumbai): `(19.07, 72.88)`
  - `BLR` (Bengaluru): `(12.97, 77.59)`
  - `HYD` (Hyderabad): `(17.39, 78.49)`
- **Completion frees both truck and driver:** `POST /assignments/{order_id}/complete` releases both the truck and the driver (`is_assigned = False`) and adds `estimated_hours` to `driver.hours_driven_today`, enabling the driver to accept subsequent orders if total hours remain `<= 9.0`.
- **Re-routing cancelled orders:** An order cancelled via `DELETE /assignments/{order_id}` may be re-routed later via `POST /orders/route`.
- **Optional fields:** `customer` (default `""`), `temp_controlled` (default `false`), and `hazmat` (default `false`) have safe defaults if omitted from JSON requests; all location, weight, volume, ID, and priority fields are strictly required.

---

## What I Would Do Next

1. **PostgreSQL + `Idempotency-Key` header:** Move from SQLite to PostgreSQL so multi-worker deployments (`gunicorn`/`uvicorn`) share true row-level `SELECT FOR UPDATE` locks across processes.
2. **Real road routing (OSRM / Google Distance Matrix):** Replace straight-line haversine estimates and fixed 40 km/h speed with road network distances and time-of-day traffic speed profiles.
3. **Batch optimization (VRP / Hungarian matching):** Instead of greedy priority-sorted sequential routing, solve global bipartite matching or multi-stop Vehicle Routing Problem (VRP) across a batch for higher fleet utilization.
4. **OpenAPI / Swagger documentation:** Add `drf-spectacular` for interactive `/docs` schema exploration.
5. **Authentication & Audit Log:** Add API key / JWT auth and an append-only `AssignmentEvent` audit table tracking every state transition.
