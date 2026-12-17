import argparse #Parses CLI flash (--mode quick | powercut | soak)
import importlib.util #Hot-loads external .py sensor drivers at runtime (case 6)
import os # file system scanning 
import queue # Thread safe FIFO buffer decoupling packeet arrival fron disk
import resource 
import sqlite3 # ACID compliant embedded database with Write ahead logging
import struct # Packs/unpacks raw 32-byte big-endian C-style binary frames
import threading
import time # & high resolution per_counter() timing
from datetime import datetime 
from gpiozero import Button # Hardware edge detection ISR on GPIO Pin 7 (Case 5) 

DB_PATH = "sqlite3_wal.db"
DRIVERS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "drivers")

# Exact 32-byte binary frame layout (Big-Endian):
# >B (1B)   : sync_byte (0xAA)
# >B (1B)   : node_id
# >B (1B)   : sensor_type (0x01=ENV_GAS, 0x02=CUSTOM_DRIVER)
# >H (2B)   : raw_temp_adc  (scaled: raw / 100.0 -> °C)
# >H (2B)   : raw_rh_adc    (scaled: raw / 100.0 -> %RH)
# >H (2B)   : raw_co_adc    (scaled: raw * 0.1   -> PPM)
# >H (2B)   : raw_smoke_adc (scaled: raw * 0.1   -> PPM)
# 19s (19B) : reserved / payload extension bytes
# >H (2B)   : CRC-16 CCITT (0x1021) over first 30 bytes
PACKET_FORMAT = ">BBBHHHH19sH"
PACKET_SIZE = struct.calcsize(PACKET_FORMAT)  # 32 bytes


class CRC16Validator:
    @staticmethod
    def compute(data: bytes) -> int:
        crc = 0xFFFF
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                if crc & 0x8000:
                    crc = ((crc << 1) ^ 0x1021) & 0xFFFF
                else:
                    crc = (crc << 1) & 0xFFFF
        return crc

    @classmethod
    def validate(cls, packet: bytes) -> bool:
        if len(packet) != PACKET_SIZE:
            return False
        body, rx_crc = packet[:30], struct.unpack(">H", packet[30:32])[0]
        return cls.compute(body) == rx_crc


class HazardEvaluator:
    CO_THRESHOLD_PPM = 50.0
    SMOKE_THRESHOLD_PPM = 150.0
    TEMP_THRESHOLD_C = 45.0

    @classmethod
    def evaluate(cls, temp_c: float, co_ppm: float, smoke_ppm: float):
        if co_ppm > cls.CO_THRESHOLD_PPM:
            return True, "CRITICAL_CO_BREACH", f"SHUTOFF_GAS_AND_EXHAUST_ON (CO={co_ppm:.1f} PPM)"
        if smoke_ppm > cls.SMOKE_THRESHOLD_PPM:
            return True, "CRITICAL_SMOKE_BREACH", f"ACTUATE_FIRE_SUPPRESSION_RELAY (Smoke={smoke_ppm:.1f} PPM)"
        if temp_c > cls.TEMP_THRESHOLD_C:
            return True, "CRITICAL_TEMP_BREACH", f"ACTUATE_HVAC_CUTOFF (Temp={temp_c:.1f} C)"
        return False, "NORMAL", None


class CentralHubDaemon:
    def __init__(self):
        os.makedirs(DRIVERS_DIR, exist_ok=True)
        self.fifo_queue = queue.Queue(maxsize=1024)
        self.shared_state_table = {}
        self.state_lock = threading.Lock()
        self.db_lock = threading.Lock()
        self.registered_drivers = {}
        self.loaded_files = set()
        self.running = True
        self.stats = {
            "rx_valid": 0,
            "rx_crc_errors": 0,
            "db_commits": 0,
            "hazards_triggered": 0,
        }

        self._init_database()
        self._init_gpio_interrupt()

    def _init_database(self):
        self.conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=FULL;")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS SENSOR_NODES (
                node_id INTEGER PRIMARY KEY,
                room_label TEXT NOT NULL,
                driver_name TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS TELEMETRY_LOGS (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                node_id INTEGER NOT NULL,
                temp_c REAL NOT NULL,
                humidity_rh REAL NOT NULL,
                co_ppm REAL NOT NULL,
                smoke_ppm REAL NOT NULL,
                extra_metric TEXT,
                status TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_telemetry_node_ts
            ON TELEMETRY_LOGS(node_id, timestamp);

            CREATE TABLE IF NOT EXISTS EVENT_LOGS (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                node_id INTEGER NOT NULL,
                hazard_type TEXT NOT NULL,
                actuation_flag INTEGER NOT NULL,
                lora_command_payload TEXT NOT NULL,
                eval_latency_ms REAL NOT NULL
            );
        """)
        self.conn.commit()

    def _init_gpio_interrupt(self):
        # Physical Pin 7 = BCM GPIO 4 (emulates LTC4412 active-low power-loss signal)
        self.power_sense = Button(4, pull_up=True, bounce_time=0.05)
        self.power_sense.when_pressed = self.emergency_power_loss_isr

    def emergency_power_loss_isr(self):
        t0 = time.perf_counter()
        with self.db_lock:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        isr_ms = (time.perf_counter() - t0) * 1000.0
        print(f"\n[ISR - CASE 5] GPIO Pin 7 Grounded! WAL Flushed to MicroSD in {isr_ms:.2f} ms (Target < 100 ms)")

    def scan_and_load_drivers(self):
        if not hasattr(self, "loaded_files"):
            self.loaded_files = set()
        for fname in sorted(os.listdir(DRIVERS_DIR)):
            if not fname.endswith(".py") or fname.startswith("_"):
                continue
            if fname in self.loaded_files:
                continue
            fpath = os.path.join(DRIVERS_DIR, fname)
            try:
                spec = importlib.util.spec_from_file_location(fname[:-3], fpath)
                if spec and spec.loader:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    if hasattr(module, "SensorDriver"):
                        driver_instance = module.SensorDriver()
                        self.registered_drivers[driver_instance.sensor_type] = driver_instance
                        self.loaded_files.add(fname)
                        print(f"[DRIVER - CASE 6] Dynamically registered '{driver_instance.name}' "
                              f"(sensor_type=0x{driver_instance.sensor_type:02X}) without restart!")
            except Exception as e:
                print(f"[DRIVER WARN] Waiting for {fname} to finish writing ({e})")

    def enqueue_packet(self, raw_packet: bytes):
        self.fifo_queue.put((time.perf_counter(), raw_packet))

    def process_packet(self, arrival_t0: float, packet: bytes):
        # Case 7: CRC-16 Validation
        if not CRC16Validator.validate(packet):
            self.stats["rx_crc_errors"] += 1
            print(f"[DROP - CASE 7] CRC-16 Checksum Failed! Rejected 32B frame | Total CRC Errors: {self.stats['rx_crc_errors']}")
            return

        sync, node_id, sensor_type, raw_t, raw_rh, raw_co, raw_smk, ext_bytes, _ = struct.unpack(PACKET_FORMAT, packet)

        # Fixed-point ADC scaling into engineering units (°C, %RH, PPM)
        temp_c = round(raw_t / 100.0, 2)
        humidity_rh = round(raw_rh / 100.0, 2)
        co_ppm = round(raw_co * 0.1, 1)
        smoke_ppm = round(raw_smk * 0.1, 1)

        # Check dynamic driver registry (Case 6)
        extra_metric = None
        driver_name = "StandardEnvDriver"
        if sensor_type in self.registered_drivers:
            drv = self.registered_drivers[sensor_type]
            driver_name = drv.name
            extra_metric = drv.parse_extension(ext_bytes)

        # Case 2: Update shared-memory state table (< 1.0 s budget, < 10 ms typical)
        now_iso = datetime.now().isoformat(timespec="milliseconds")
        with self.state_lock:
            self.shared_state_table[node_id] = {
                "timestamp": now_iso,
                "temp_c": temp_c,
                "humidity_rh": humidity_rh,
                "co_ppm": co_ppm,
                "smoke_ppm": smoke_ppm,
                "extra_metric": extra_metric,
            }
        state_latency_ms = (time.perf_counter() - arrival_t0) * 1000.0

        # Case 4: HazardEvaluator transition (< 50 ms budget)
        eval_t0 = time.perf_counter()
        is_hazard, status, lora_cmd = HazardEvaluator.evaluate(temp_c, co_ppm, smoke_ppm)
        eval_latency_ms = (time.perf_counter() - eval_t0) * 1000.0

        # Case 3: Commit to SQLite 3 WAL storage
        with self.db_lock:
            self.conn.execute("""
                INSERT INTO SENSOR_NODES (node_id, room_label, driver_name, last_seen)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    driver_name=excluded.driver_name,
                    last_seen=excluded.last_seen
            """, (node_id, f"Room_{node_id}", driver_name, now_iso))

            self.conn.execute("""
                INSERT INTO TELEMETRY_LOGS
                (timestamp, node_id, temp_c, humidity_rh, co_ppm, smoke_ppm, extra_metric, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (now_iso, node_id, temp_c, humidity_rh, co_ppm, smoke_ppm, extra_metric, status))

            if is_hazard:
                self.conn.execute("""
                    INSERT INTO EVENT_LOGS
                    (timestamp, node_id, hazard_type, actuation_flag, lora_command_payload, eval_latency_ms)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (now_iso, node_id, status, 1, lora_cmd, round(eval_latency_ms, 3)))

            self.conn.commit()

        self.stats["rx_valid"] += 1
        self.stats["db_commits"] += 1
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

        ext_str = f" | Ext: {extra_metric}" if extra_metric else ""
        print(
            f"[OK #{self.stats['db_commits']:03d}] Node {node_id} | {temp_c:.2f}°C | {humidity_rh:.2f}%RH | "
            f"CO:{co_ppm:.1f}PPM | Smoke:{smoke_ppm:.1f}PPM{ext_str} | "
            f"StateUpd:{state_latency_ms:.2f}ms | RSS:{rss_mb:.1f}MB"
        )

        if is_hazard:
            self.stats["hazards_triggered"] += 1
            print(
                f"   >>> [HAZARD - CASE 4] {status} | Eval->Flag:{eval_latency_ms:.3f}ms (<50ms) | "
                f"Queued LoRa TX: '{lora_cmd}'"
            )

    def worker_loop(self):
        while self.running:
            self.scan_and_load_drivers()
            try:
                arrival_t0, pkt = self.fifo_queue.get(timeout=0.5)
                self.process_packet(arrival_t0, pkt)
                self.fifo_queue.task_done()
            except queue.Empty:
                continue

    def shutdown(self):
        self.running = False
        with self.db_lock:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            self.conn.close()


def build_32byte_packet(node_id: int, sensor_type: int, temp_c: float, rh: float,
                        co_ppm: float, smoke_ppm: float, ext_bytes: bytes = b"\x00" * 19,
                        corrupt_crc: bool = False) -> bytes:
    body = struct.pack(
        ">BBBHHHH19s",
        0xAA,
        node_id,
        sensor_type,
        int(temp_c * 100),
        int(rh * 100),
        int(co_ppm * 10),
        int(smoke_ppm * 10),
        ext_bytes.ljust(19, b"\x00")[:19],
    )
    crc = CRC16Validator.compute(body)
    if corrupt_crc:
        crc ^= 0xFFFF
    return body + struct.pack(">H", crc)


def run_synthetic_harness(daemon: CentralHubDaemon, mode: str):
    if mode == "quick":
        total_packets = 12       # 1-minute functional pass across all cases
    elif mode == "powercut":
        total_packets = 100      # Case 3: 100 cycles (~8.5 min) for physical 5V unplug test
    else:
        total_packets = 720      # Case 8: 720 packets @ 5s cadence = 60 minutes (1-hour soak)

    print(f"=== Synthetic Telemetry Harness Started | Mode: {mode.upper()} | Target: {total_packets} Packets @ 5s Cadence ===")
    for i in range(1, total_packets + 1):
        node_id = (i % 4) + 1
        # Inject intentional CRC failure every 15th packet (and packet #3 in quick mode)
        if (mode == "quick" and i == 3) or (i % 15 == 0):
            pkt = build_32byte_packet(node_id, 0x01, 22.5, 45.0, 10.0, 5.0, corrupt_crc=True)
        # Inject critical CO/Smoke hazard every 20th packet (and packet #5 in quick mode)
        elif (mode == "quick" and i == 5) or (i % 20 == 0):
            pkt = build_32byte_packet(node_id, 0x01, 26.8, 48.0, 78.5, 22.0)
        # Send custom driver packet (sensor_type=0x02) every 4th packet to test Case 6
        elif i % 4 == 0:
            ext = struct.pack(">H", 10132)  # 1013.2 hPa barometric pressure
            pkt = build_32byte_packet(node_id, 0x02, 21.9, 44.2, 8.0, 3.0, ext_bytes=ext)
        else:
            pkt = build_32byte_packet(node_id, 0x01, 21.5 + (i % 5) * 0.3, 44.0 + (i % 4), 9.0 + (i % 6), 4.0)

        daemon.enqueue_packet(pkt)
        time.sleep(5.0)

    print(f"\n=== Harness Complete ({total_packets} packets dispatched) ===")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CCC Central Hub PoC Daemon")
    parser.add_argument("--mode", choices=["quick", "powercut", "soak"], default="soak",
                        help="quick=12 pkts (1m), powercut=100 pkts (8.5m), soak=720 pkts (60m)")
    args = parser.parse_args()

    print("=================================================================")
    print("  CITADEL CONTROLS COLLECTIVE - CENTRAL HUB POC DAEMON (PI 4B)")
    print("  DB: sqlite3_wal.db (WAL) | FIFO Queue: Active | GPIO Pin 7 ISR")
    print("=================================================================")

    daemon = CentralHubDaemon()
    worker = threading.Thread(target=daemon.worker_loop, daemon=True)
    worker.start()

    try:
        run_synthetic_harness(daemon, args.mode)
        print("Holding daemon open for GPIO Pin 7 / dynamic driver checks. Press Ctrl+C to exit.")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down cleanly...")
        daemon.shutdown()
        print(f"Final Stats: {daemon.stats}")
