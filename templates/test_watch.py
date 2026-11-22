import asyncio
from bleak import BleakClient, BleakScanner

WATCH_MAC = "F9:C7:69:3F:0D:37"

BATTERY_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
HR_UUID      = "00002a37-0000-1000-8000-00805f9b34fb"
STEPS_UUID   = "0000fea1-0000-1000-8000-00805f9b34fb"
FEE1_UUID    = "0000fee1-0000-1000-8000-00805f9b34fb"
FEE3_UUID    = "0000fee3-0000-1000-8000-00805f9b34fb"

def hr_handler(sender, data):
    flags = data[0]
    bpm = data[1] if (flags & 0x01) == 0 else int.from_bytes(data[1:3], byteorder="little")
    print(f"[HEART RATE] {bpm} BPM")

def steps_handler(sender, data):
    if len(data) >= 4 and (data[0] & 0x01):
        steps = int.from_bytes(data[1:4], byteorder="little")
        print(f"[STEPS] {steps}")

def custom_handler(name):
    def handler(sender, data):
        print(f"[{name}] HEX: {data.hex(' ')} | NUMBERS: {list(data)}")
    return handler

async def read_forever():
    device = None
    while device is None:
        print("Searching for the watch... (Awake the screen of watch)")
        device = await BleakScanner.find_device_by_address(WATCH_MAC, timeout=10.0)
        if device is None:
            print("Not found, Trying again after 2 seconds...")
            await asyncio.sleep(2)

    print(f"Found: {device.name} ({device.address}). Connecting...")
    async with BleakClient(device, timeout=20.0) as client:
        print("Connected:", client.is_connected)

        bat = await client.read_gatt_char(BATTERY_UUID)
        print(f"[BATTERY] {bat[0]}%")

        for uuid, fn, label in [
            (HR_UUID, hr_handler, "Heart Rate"),
            (STEPS_UUID, steps_handler, "Steps"),
            (FEE1_UUID, custom_handler("FEE1"), "Custom FEE1"),
            (FEE3_UUID, custom_handler("FEE3"), "Custom FEE3"),
        ]:
            try:
                await client.start_notify(uuid, fn)
                print(f"Listening for {label}...")
            except Exception as e:
                print(f"Skip {label}: {e}")

        print("\nLive mode ON! Press Ctrl+C to turn off")
        print("Now measuring the Heart rate and SpO2 from watch...\n")

        while client.is_connected:
            await asyncio.sleep(1)

try:
    asyncio.run(read_forever())
except KeyboardInterrupt:
    print("\nStopped by user.")