# Central Hub Proof of Concept (`poc_test.py`)

Standalone verification harness for the **Citadel Controls Collective (CCC)** Modular Smart Home Test Bench **Data Processing & Storage Module** (Raspberry Pi 4 Model B, 4 GB)[span_0](start_span)[span_0](end_span).

Validates 32-byte big-endian binary telemetry framing (`>BBBHHHH19sH`), **CRC-16-CCITT (`0x1021`)** validation, sub-second state table updates, closed-loop hazard alerts, **SQLite 3 Write-Ahead Logging (WAL)** persistence, dynamic driver registration, and **GPIO Pin 7 (`BCM GPIO 4`)** AC-outage emergency flushing[span_1](start_span)[span_1](end_span).

---

## Prerequisites

- Raspberry Pi 4 Model B (4 GB) running Raspberry Pi OS / Debian Bookworm[span_2](start_span)[span_2](end_span)
- Python 3.9+ (standard libraries: `sqlite3`, `struct`, `threading`, `queue`, `time`)[span_3](start_span)[span_3](end_span)
- `sqlite3` CLI installed (`sudo apt install -y sqlite3`)
- Official 5.1 V / 3.0 A USB-C power supply[span_4](start_span)[span_4](end_span)
- Female-to-female jumper wire (for Case 5 GPIO Pin 7 power-loss simulation)[span_5](start_span)[span_5](end_span)

---

## Quick Start & Operating Modes

1. **Connect to the Pi** (via hotspot or Ethernet backup):
   ```bash
   ssh pi@ccc-hub.local
   # Ethernet fallback:
   ssh pi@169.254.10.2
   ```

2. **Navigate to the project directory:**
   ```bash
   cd ~/ccc-hub
   ```

3. **Run `poc_test.py` in the mode you need:**
   ```bash
   # Quick standalone verification (runs Cases 1–4, 6–7 in a short cycle)
   python3 poc_test.py --mode quick

   # Power-cut / AC mains outage test (waits for GPIO Pin 7 falling-edge ISR)
   python3 poc_test.py --mode powercut

   # Continuous soak / burn-in test (extended 5–10 s polling for stability & DB growth)
   python3 poc_test.py --mode soak
   ```

| Mode Flag | Purpose | Typical Use |
| :--- | :--- | :--- |
| `--mode quick` | Fast end-to-end check of telemetry parsing, CRC-16 validation, hazard triggers, and DB commits | Live Demo #1 & quick sanity checks |
| `--mode powercut` | Listens for a falling-edge interrupt on **Physical Pin 7 (`GPIO 4`)** and runs `PRAGMA wal_checkpoint(TRUNCATE);` | Case 5 LTC4412 AC-outage simulation |
| `--mode soak` | Runs continuous multi-room ingestion at 5–10 s intervals to verify stability and zero memory leaks | Long-running / 24-hour burn-in validation |

---

## Verification Guide (Cases 1–7)

### Case 1: Central Hub Initialization and Boot
Verify hardware power, Linux boot, database mounting, and FIFO queue startup[span_6](start_span)[span_6](end_span).

1. **Hardware LED Check (No Code Needed):** Press the power button / plug in the official 5.1 V / 3.0 A USB-C power supply[span_7](start_span)[span_7](end_span). You do **not** need to run any code to verify the power light—just visually confirm the **red PWR LED stays solid** (`> 4.63 V`) and the **green ACT LED blinks** during OS boot[span_8](start_span)[span_8](end_span).
2. Once Debian boots to the terminal, launch the daemon:
   ```bash
   python3 poc_test.py --mode quick
   ```
3. **Verify:** Terminal prints the startup banner confirming `sqlite3_wal.db` is mounted in `WAL` mode and the in-memory FIFO queue is initialized[span_9](start_span)[span_9](end_span).

Check that WAL mode is active:
```bash
sqlite3 sqlite3_wal.db "PRAGMA journal_mode;"
# Expected output: wal
```

---

### Case 2: Telemetry Ingestion and State Update (`< 1.0 s`)
Verify valid 32-byte binary frame ingestion, `0x1021` CRC-16 validation, fixed-point scaling, and sub-second state table updates[span_10](start_span)[span_10](end_span).

1. Run in quick mode:
   ```bash
   python3 poc_test.py --mode quick
   ```
2. **Verify:**
   - Incoming 32-byte binary frames pass `CRC16Validator` (`0x1021` polynomial)[span_11](start_span)[span_11](end_span).
   - Raw values scale to engineering units (`°C`, `%RH`, `PPM`)[span_12](start_span)[span_12](end_span).
   - State table update latency prints `< 1.0 s` (typical pipeline latency `< 10 ms`)[span_13](start_span)[span_13](end_span).

---

### Case 3: Non-Volatile Database Persistence
Verify continuous telemetry commits to the MicroSD card without locking conflicts[span_14](start_span)[span_14](end_span).

1. Run `python3 poc_test.py --mode soak` (or let `--mode quick` complete **10 consecutive sampling cycles**).
2. In a second terminal window, print the row count and recent records:
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT COUNT(*) AS total_rows FROM TELEMETRY_LOGS;"
   sqlite3 -header -column sqlite3_wal.db "SELECT * FROM TELEMETRY_LOGS ORDER BY rowid DESC LIMIT 10;"
   ```
3. **Verify:** Total row count increments by 10 with zero dropped valid frames[span_15](start_span)[span_15](end_span), and `sqlite3_wal.db-wal` / `-shm` files exist alongside `sqlite3_wal.db`:
   ```bash
   ls -lh sqlite3_wal.db*
   ```

---

### Case 4: Closed-Loop Hazard Actuation Trigger (`< 1.0 s`)
Verify that a hazardous sensor threshold breach (e.g., `CO > 50 PPM` or smoke alert) triggers an immediate alarm flag and logs to `ALARM_EVENT_LOGS`[span_16](start_span)[span_16](end_span).

1. During `--mode quick`, observe the injected hazard frame in the terminal output.
2. Print the alarm event table to confirm the breach and response timestamp:
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT * FROM ALARM_EVENT_LOGS ORDER BY rowid DESC LIMIT 5;"
   ```
3. **Verify:** `HazardEvaluator` asserts the alarm flag and cutoff command in `< 1.0 s`, and a matching row is recorded in `ALARM_EVENT_LOGS`[span_17](start_span)[span_17](end_span).

---

### Case 5: Emergency Power Drop & Database Sync (GPIO Pin 7)
Simulate the **LTC4412** AC mains power-loss interrupt (`Physical Pin 7 / BCM GPIO 4`) and confirm an immediate WAL checkpoint flush with zero database corruption[span_18](start_span)[span_18](end_span).

1. Before running the power-cut test, record the current row count:
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT COUNT(*) AS pre_cut_rows FROM TELEMETRY_LOGS;"
   ```
2. Start `poc_test.py` in power-cut mode:
   ```bash
   python3 poc_test.py --mode powercut
   ```
3. While it is running, momentarily jumper **Physical Pin 7 (GPIO 4)** to **GND (e.g., Pin 6 or Pin 9)** to trigger the falling-edge ISR[span_19](start_span)[span_19](end_span).
4. Verify the terminal reports the ISR firing and executing `PRAGMA wal_checkpoint(TRUNCATE);`.
5. After the simulated power drop, print the table count and run SQLite's built-in integrity check:
   ```bash
   sqlite3 sqlite3_wal.db "PRAGMA integrity_check;"
   # Expected output: ok

   sqlite3 -header -column sqlite3_wal.db "SELECT COUNT(*) AS post_cut_rows FROM TELEMETRY_LOGS;"
   sqlite3 -header -column sqlite3_wal.db "SELECT * FROM TELEMETRY_LOGS ORDER BY rowid DESC LIMIT 5;"
   ```
6. **Verify:** `integrity_check` returns `ok`, `post_cut_rows >= pre_cut_rows`, timestamps are continuous, and zero records are corrupted or lost[span_20](start_span)[span_20](end_span).

---

### Case 6: Modular Driver Registration
Verify that a new drop-in sensor driver registers dynamically without restarting the daemon or editing the core scheduler[span_21](start_span)[span_21](end_span).

1. While `poc_test.py --mode soak` (or `--mode quick`) is running, copy or place `mock_sensor_driver.py` into the `drivers/` directory[span_22](start_span)[span_22](end_span).
2. Inject a test packet matching the mock sensor's identifier[span_23](start_span)[span_23](end_span).
3. **Verify:** Terminal logs dynamic registration of `mock_sensor_driver.py` and confirms incoming readings are parsed and committed[span_24](start_span)[span_24](end_span):
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT * FROM TELEMETRY_LOGS ORDER BY rowid DESC LIMIT 5;"
   ```

---

### Case 7: Corrupted Frame Rejection (CRC-16)
Verify that bit-corrupted 32-byte telemetry packets are dropped before reaching the database[span_25](start_span)[span_25](end_span).

1. Record the row count before injecting a corrupted packet:
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT COUNT(*) AS before_bad_crc FROM TELEMETRY_LOGS;"
   ```
2. Run `--mode quick` (or inject a simulated 32-byte frame with an intentionally inverted CRC-16 checksum)[span_26](start_span)[span_26](end_span).
3. Check the row count afterward:
   ```bash
   sqlite3 -header -column sqlite3_wal.db "SELECT COUNT(*) AS after_bad_crc FROM TELEMETRY_LOGS;"
   ```
4. **Verify:** `CRC16Validator` flags the checksum mismatch, drops the packet, increments the error counter in the console log, and `after_bad_crc` equals `before_bad_crc` (zero corrupted rows written)[span_27](start_span)[span_27](end_span).

---

## Useful One-Line SQLite Inspection Commands

Print all table names in the database:
```bash
sqlite3 sqlite3_wal.db ".tables"
```

Print the latest 5 entries from every core table:
```bash
sqlite3 -header -column sqlite3_wal.db "
SELECT '--- TELEMETRY_LOGS ---';
SELECT * FROM TELEMETRY_LOGS ORDER BY rowid DESC LIMIT 5;
SELECT '--- ALARM_EVENT_LOGS ---';
SELECT * FROM ALARM_EVENT_LOGS ORDER BY rowid DESC LIMIT 5;
"
```

Clear test logs before a clean Demo run:
```bash
sqlite3 sqlite3_wal.db "DELETE FROM TELEMETRY_LOGS; DELETE FROM ALARM_EVENT_LOGS; PRAGMA wal_checkpoint(TRUNCATE);"
```
