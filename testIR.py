from smbus2 import SMBus, i2c_msg
import time

BUS = 1
ADDR = 0x5A

def read_mlx_reg(reg):
    with SMBus(BUS) as bus:
        # Write register address without STOP condition
        write_msg = i2c_msg.write(ADDR, [reg])
        # Read 3 bytes (Data Low, Data High, PEC) with Repeated START
        read_msg = i2c_msg.read(ADDR, 3)
        
        bus.i2c_rdwr(write_msg, read_msg)
        
        data = list(read_msg)
        low = data[0]
        high = data[1]
        pec = data[2]
        
        raw = (high << 8) | low
        
        # Mask flag bit if present
        raw_clean = raw & 0x7FFF
        
        celsius = (raw_clean * 0.02) - 273.15
        return celsius, low, high

print("Testing i2c_msg repeated start:")
for reg_name, reg in [("Ambient (0x06)", 0x06), ("Object (0x07)", 0x07)]:
    celsius, low, high = read_mlx_reg(reg)
    print(f"{reg_name}: {celsius:.2f} °C (Raw: High=0x{high:02x}, Low=0x{low:02x})")

