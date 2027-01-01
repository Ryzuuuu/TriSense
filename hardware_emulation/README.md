# Hardware emulation

A virtual Raspberry Pi 4 that runs the unmodified TriSense drivers on a PC. It was written because the wearable has not been assembled yet. **It is an emulation, not a hardware test.** Its parts behave as their data sheets say, and real parts still have to be measured.

| File | Content |
|---|---|
| `board.py` | GPIO with setup and cleanup rules, reserved I2C and I2S pins, HC-SR04 sensors with echo timing and air temperature, virtual or real clock with optional processor pauses |
| `experiments.py` | Tests in virtual time: `pins accuracy period walk stalls pole` |
| `realtime.py` | Tests in real time: `switch oled deaf mute budget` |
| `results/` | One JSON file per test |

```bash
python hardware_emulation/experiments.py pins period      # any names from the table
python hardware_emulation/realtime.py switch
```

`oled` and `budget` read the transcripts of the speech test, and `deaf` and `mute` need the speech model and the WLASL videos, which are not part of the repository. The saved results of all tests are included.
