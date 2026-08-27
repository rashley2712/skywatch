from smbus2 import SMBus, i2c_msg

ADDR = 0x5A

def read_reg(reg):
    try:
        with SMBus(1) as bus:
            w = i2c_msg.write(ADDR, [reg])
            r = i2c_msg.read(ADDR, 3)
            bus.i2c_rdwr(w, r)
            data = list(r)
            raw = (data[1] << 8) | data[0]
            temp = (raw & 0x7FFF) * 0.02 - 273.15
            return f"Raw: 0x{raw:04x} -> {temp:7.2f} °C"
    except Exception as e:
        return f"Error: {e}"

print("=== MLX90614 RAM SCAN (0x00 - 0x0F) ===")
for r in range(0x00, 0x10):
    print(f"Reg 0x{r:02x}: {read_reg(r)}")

