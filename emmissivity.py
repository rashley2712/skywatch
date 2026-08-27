from smbus2 import SMBus, i2c_msg

ADDR = 0x5A
EEPROM_EMISSIVITY = 0x24  # 0x20 + 0x04

with SMBus(1) as bus:
    # Read EEPROM 0x24
    w = i2c_msg.write(ADDR, [EEPROM_EMISSIVITY])
    r = i2c_msg.read(ADDR, 3)
    bus.i2c_rdwr(w, r)
    data = list(r)
    raw_emiss = (data[1] << 8) | data[0]
    
    # Standard emissivity scale: Emissivity = raw / 65535
    emissivity = raw_emiss / 65535.0
    
    print(f"EEPROM 0x24 Raw: 0x{raw_emiss:04x} ({raw_emiss})")
    print(f"Calculated Emissivity: {emissivity:.4f} (Default factory = 1.0000 / 0xFFFF)")

