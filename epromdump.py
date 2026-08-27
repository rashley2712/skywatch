from smbus2 import SMBus, i2c_msg

ADDR = 0x5A

with SMBus(1) as bus:
    print(f"{'Addr':<6} | {'EEPROM Hex'}")
    print("-" * 25)
    for reg in range(0x20, 0x3C):
        w = i2c_msg.write(ADDR, [reg])
        r = i2c_msg.read(ADDR, 3)
        bus.i2c_rdwr(w, r)
        data = list(r)
        val = (data[1] << 8) | data[0]
        print(f"0x{reg:02x}   | 0x{val:04x}")
