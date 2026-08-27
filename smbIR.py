from smbus2 import SMBus, i2c_msg

ADDR = 0x5A

with SMBus(1) as bus:
    for reg, label in [(0x06, "Ambient"), (0x07, "Object")]:
        w = i2c_msg.write(ADDR, [reg])
        r = i2c_msg.read(ADDR, 3)
        bus.i2c_rdwr(w, r)
        data = list(r)
        raw = (data[1] << 8) | data[0]
        celsius = (raw & 0x7FFF) * 0.02 - 273.15
        print(f"{label} (0x{reg:02x}): Raw=0x{raw:04x} -> {celsius:.2f} °C")

