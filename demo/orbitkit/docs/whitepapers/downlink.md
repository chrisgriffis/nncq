# The orbitkit downlink
*How a frame becomes packets, and where bad frames are dropped. Written by an AI assistant with nncq over MCP (ask, call_trace, called_by, depends, uml_view); every claim cited to file:line.*

## Summary
Every second, `groundd` asks the scheduler for work; while a pass is tracked, the telemetry pipeline pulls raw bytes from the radio, hands them to a protocol decoder and fans the resulting packets out to every sink.
Transport-level rejection happens in one place, `FramedDecoder::decode`, before any protocol code sees the frame (`libs/telemetry/src/Decoder.cpp:23`, `libs/telemetry/include/orbitkit/telemetry/Decoder.h:30`); every outcome is then counted in `Pipeline::account` (`libs/telemetry/src/Pipeline.cpp:55`).

## 1. The per-tick call chain
`main` builds a `Station`, plans passes with `prepare`, then hands control to `serve` (`apps/groundd/main.cpp:45`, `apps/groundd/main.cpp:46`, `apps/groundd/main.cpp:50`).
The `Station` constructor wires the radio, a decoder chosen by `makeDecoder(config_.protocol)`, the sinks and the scheduler (`apps/groundd/Station.cpp:24`, `apps/groundd/Station.cpp:25`, `apps/groundd/Station.cpp:30`).
`Station::serve` calls `Scheduler::tick` once per loop and sleeps one second unless the clock is frozen (`apps/groundd/Station.cpp:85`, `apps/groundd/Station.cpp:87`).
`Scheduler::tick` runs the pipeline only when the active pass is in the `Tracking` phase and the tracker is locked, with a budget of `framesPerTick_` (32) frames (`libs/sched/src/Scheduler.cpp:70`, `libs/sched/src/Scheduler.cpp:71`, `libs/sched/include/orbitkit/sched/Scheduler.h:47`).

```mermaid
flowchart LR
    main["groundd main"] --> serve["Station.serve"]
    serve -->|"every second"| tick["Scheduler.tick"]
    tick -->|"Tracking and locked"| run["Pipeline.run"]
    run --> recv["IRadio.receive"] --> decode["FramedDecoder.decode"]
    decode --> crc["Crc.check"]
    crc -->|"CRC ok"| body["decodeBody"]
    body -->|"Ok"| sinks["ISink.write on every sink"]
    decode -.->|"NoSync or Truncated"| dropped["stats.dropped"]
    body -.->|"Truncated or Unsupported"| dropped
    crc -.->|"BadCrc"| crcerr["stats.crcErrors"]
```

## 2. Scheduling context
Each tick, `pickNext` chooses the in-view pass with the highest priority, breaking ties on maximum elevation (`libs/sched/src/Scheduler.cpp:37`, `libs/sched/src/Scheduler.cpp:38`).
`Tracker::update` points the antenna using `Ephemeris::lookAngle` and counts a miss whenever the satellite is outside a 15 degree beam half-width; `locked()` requires zero misses (`libs/sched/src/Tracker.cpp:28`, `libs/sched/src/Tracker.cpp:9`, `libs/sched/src/Tracker.cpp:37`, `libs/sched/include/orbitkit/sched/Tracker.h:19`).
`Pass::advance` sets aside the first and last 30 seconds of a pass as `Acquiring` and `Fading` (`libs/sched/src/Pass.cpp:24`, `libs/sched/src/Pass.cpp:26`), so in those ticks the pipeline does not run at all: nothing is decoded and nothing is counted.

## 3. Inside Pipeline::run
Each iteration clears a scratch buffer and asks the radio for up to `kMaxFrameBytes` (1024) bytes; a zero-byte read ends the run early (`libs/telemetry/src/Pipeline.cpp:12`, `libs/telemetry/src/Pipeline.cpp:31`, `libs/telemetry/src/Pipeline.cpp:32`).
The frame is stamped with the clock, decoded, and accounted before its status is checked, so every frame is counted (`libs/telemetry/src/Pipeline.cpp:34`, `libs/telemetry/src/Pipeline.cpp:35`, `libs/telemetry/src/Pipeline.cpp:36`).
A non-`Ok` result is skipped with `continue`; otherwise each packet gets the receive time and a back-pointer to its frame and is written to every sink (`libs/telemetry/src/Pipeline.cpp:37`, `libs/telemetry/src/Pipeline.cpp:40`, `libs/telemetry/src/Pipeline.cpp:41`, `libs/telemetry/src/Pipeline.cpp:52`); that pointer is valid only during dispatch, as the frame is a loop-local (`libs/telemetry/include/orbitkit/telemetry/Packet.h:17`, `libs/telemetry/src/Pipeline.cpp:33`).
Accounting is explicit: `BadCrc` feeds `crcErrors`, every other failure feeds `dropped`, and packets and mean SNR are accumulated (`libs/telemetry/src/Pipeline.cpp:58`, `libs/telemetry/src/Pipeline.cpp:61`, `libs/telemetry/src/Pipeline.cpp:62`, `libs/telemetry/src/Pipeline.cpp:63`).

```mermaid
sequenceDiagram
    participant Pipeline
    participant IRadio
    participant IDecoder
    participant Crc
    participant ISink
    loop up to frameBudget frames
        Pipeline->>IRadio: receive scratch, up to 1024 bytes
        IRadio-->>Pipeline: byte count, zero ends the run
        Pipeline->>IDecoder: decode scratch into frame
        IDecoder->>IDecoder: findSync
        IDecoder->>Crc: check body over frameSize bytes
        Crc-->>IDecoder: true or false
        IDecoder-->>Pipeline: DecodeResult
        Pipeline->>Pipeline: account result
        alt result ok
            Pipeline->>ISink: write each packet to every sink
        else not ok
            Pipeline->>Pipeline: continue, frame dropped
        end
    end
```

## 4. The decoder family
`IDecoder` is a two-method interface, `decode` and `protocol`, returning a `DecodeResult` whose `ok()` means status `Ok` (`libs/telemetry/include/orbitkit/telemetry/Decoder.h:21`, `libs/telemetry/include/orbitkit/telemetry/Decoder.h:17`).
`DecodeStatus` has exactly five values: `Ok`, `NoSync`, `BadCrc`, `Truncated` and `Unsupported` (`libs/telemetry/include/orbitkit/telemetry/Decoder.h:11`).
`FramedDecoder` owns sync search, length check and CRC, and leaves the protocol body to the pure virtual `decodeBody` (`libs/telemetry/include/orbitkit/telemetry/Decoder.h:29`, `libs/telemetry/include/orbitkit/telemetry/Decoder.h:40`).
`CcsdsDecoder` syncs on ASM `0x1ACFFC1D` with 223-byte frames, `Ax25Decoder` on `0x7E7E7E7E` with 256-byte frames, and `BeaconDecoder` relabels its packets as APID `0x100` (`libs/telemetry/include/orbitkit/telemetry/CcsdsDecoder.h:9`, `libs/telemetry/include/orbitkit/telemetry/CcsdsDecoder.h:11`, `libs/telemetry/src/Ax25Decoder.cpp:8`, `libs/telemetry/src/Ax25Decoder.cpp:13`, `libs/telemetry/src/Ax25Decoder.cpp:55`).
`makeDecoder` maps `ccsds`, plus `ax25` and `beacon` with a callsign suffix, and falls back to CCSDS with a warning for anything else (`libs/telemetry/src/Pipeline.cpp:78`, `libs/telemetry/src/Pipeline.cpp:84`).

```mermaid
classDiagram
    class IDecoder {
        <<interface>>
        +decode(raw, frame) DecodeResult
        +protocol()
    }
    class FramedDecoder {
        +decode(raw, frame) DecodeResult
        +crcFailures()
        #findSync(raw)
        #decodeBody(body, size, frame) DecodeResult
    }
    class CcsdsDecoder {
        #decodeBody(body, size, frame) DecodeResult
        -parseHeader(body)
        -extractPackets(data, size, out)
    }
    class Ax25Decoder {
        +callsign()
        #decodeBody(body, size, frame) DecodeResult
        #readCallsign(field)
    }
    class DecodeResult {
        +status
        +packets
        +ok() bool
    }
    IDecoder <|-- FramedDecoder
    FramedDecoder <|-- CcsdsDecoder
    FramedDecoder <|-- Ax25Decoder
    Ax25Decoder <|-- BeaconDecoder
    IDecoder ..> DecodeResult : returns
```

## 5. Where frames are dropped
`findSync` slides a 32-bit window over the buffer and returns the first byte after the marker, or the buffer size if there is none, which yields `NoSync` (`libs/telemetry/src/Decoder.cpp:16`, `libs/telemetry/src/Decoder.cpp:18`, `libs/telemetry/src/Decoder.cpp:20`, `libs/telemetry/src/Decoder.cpp:28`).
The remaining gates run in a fixed order, length first and CRC second; a CRC failure also bumps the decoder's own `crcFailures_` (`libs/telemetry/src/Decoder.cpp:31`):

```cpp
    if (raw.size() - start < frameSize_) {
        result.status = DecodeStatus::Truncated;
        return result;
    }
    const std::uint8_t* body = raw.data() + start;
    if (!core::Crc::check(body, frameSize_)) {
        ++crcFailures_;
        result.status = DecodeStatus::BadCrc;   // corrupted on the air: drop the whole frame
        return result;
    }
    return decodeBody(body, frameSize_ - 2, frame);
```

Protocol code adds its own rejections: CCSDS returns `Truncated` for a body under 6 bytes, AX.25 for one under 16 bytes, and AX.25 returns `Unsupported` for another satellite's callsign (`libs/telemetry/src/CcsdsDecoder.cpp:40`, `libs/telemetry/src/Ax25Decoder.cpp:31`, `libs/telemetry/src/Ax25Decoder.cpp:36`).
Not every loss is a drop: idle frames on virtual channel 7 and idle packets on APID `0x7FF` decode as `Ok` with no packets, and a packet spilling into the next frame is cut because reassembly is not implemented (`libs/telemetry/src/CcsdsDecoder.cpp:13`, `libs/telemetry/src/CcsdsDecoder.cpp:27`, `libs/telemetry/src/CcsdsDecoder.cpp:26`).

```mermaid
stateDiagram-v2
    state "stats.dropped" as Dropped
    state "stats.crcErrors" as CrcErrors
    [*] --> Received
    Received --> NoSync : no sync marker
    Received --> Synced : marker found
    Synced --> Truncated : fewer than frameSize bytes
    Synced --> CrcChecked : full frame present
    CrcChecked --> BadCrc : CRC-16 mismatch
    CrcChecked --> BodyDecoded : CRC-16 ok
    BodyDecoded --> Truncated : body too short
    BodyDecoded --> Unsupported : foreign AX.25 callsign
    BodyDecoded --> Ok : packets extracted
    NoSync --> Dropped
    Truncated --> Dropped
    Unsupported --> Dropped
    BadCrc --> CrcErrors
    Ok --> [*] : dispatched to sinks
```

## 6. The CRC
Frames carry CRC-16/CCITT-FALSE in their last two bytes, while CRC-32 protects archive files; `ccitt16` is table-driven with polynomial `0x1021` and seed `0xFFFF` (`libs/core/include/orbitkit/core/Crc.h:7`, `libs/core/include/orbitkit/core/Crc.h:8`, `libs/core/src/Crc.cpp:14`, `libs/core/include/orbitkit/core/Crc.h:11`).
`Crc::check` rejects anything under 3 bytes, then compares the CRC of all but the last two bytes with the big-endian trailer (`libs/core/src/Crc.cpp:44`, `libs/core/src/Crc.cpp:46`, `libs/core/src/Crc.cpp:47`).

## 7. The Python offline twins
The Python package declares itself the twin of `telemetry::IDecoder` and bit-compatible with `core::Crc` (`python/orbitkit_tools/decoders.py:1`, `python/orbitkit_tools/crc.py:1`).
- **Mirrors:** the same five statuses and the same gate order of no sync, truncated, bad CRC, then body minus CRC (`python/orbitkit_tools/decoders.py:12`, `python/orbitkit_tools/decoders.py:44`, `python/orbitkit_tools/decoders.py:47`, `python/orbitkit_tools/decoders.py:49`, `python/orbitkit_tools/decoders.py:52`).
- **Mirrors:** the CRC table, seed and check (`python/orbitkit_tools/crc.py:10`, `python/orbitkit_tools/crc.py:14`, `python/orbitkit_tools/crc.py:25`), plus the hex replay format `LoopbackRadio` reads (`python/orbitkit_tools/frames.py:61`).
- **Drifts:** Python `CcsdsDecoder.decode_body` has no short-body guard and no sequence tracking (`python/orbitkit_tools/decoders.py:65`), unlike `libs/telemetry/src/CcsdsDecoder.cpp:40` and `libs/telemetry/src/CcsdsDecoder.cpp:45`.
- **Drifts:** `make_decoder` falls back to CCSDS silently (`python/orbitkit_tools/decoders.py:130`), while C++ logs a warning (`libs/telemetry/src/Pipeline.cpp:84`).
- **Richer:** pass reports count every status separately and define frame error rate as `BAD_CRC` over frames (`python/orbitkit_tools/report.py:50`, `python/orbitkit_tools/report.py:27`), whereas C++ folds three statuses into `dropped`.

## 8. What the tests pin down
`pipeline_decodes_good_frames_and_counts_crc_errors` injects three frames with the middle one corrupted, then asserts 2 packets dispatched, 3 frames seen and 1 CRC error (`tests/test_pipeline.cpp:45`, `tests/test_pipeline.cpp:51`, `tests/test_pipeline.cpp:58`, `tests/test_pipeline.cpp:59`, `tests/test_pipeline.cpp:60`).
`check_rejects_a_flipped_bit` proves a single flipped bit fails `Crc::check`, and both CRCs are pinned to the standard `123456789` reference vectors (`tests/test_crc.cpp:18`, `tests/test_crc.cpp:26`, `tests/test_crc.cpp:9`, `tests/test_crc.cpp:15`).
The Python twin repeats the corrupted-frame case and checks that `crc_failures` reaches 1 (`python/tests/test_decoders.py:21`, `python/tests/test_decoders.py:25`, `python/tests/test_decoders.py:26`).
No test covers `NoSync`, `Truncated` or `Unsupported`, and none asserts `stats().dropped`.

## 9. Risks and follow-ups
- **Stats only cover the last pass.** A pass change calls `Pipeline::reset`, which zeroes the stats (`libs/sched/src/Scheduler.cpp:58`, `libs/telemetry/src/Pipeline.cpp:70`), yet `serve` reports them and derives its exit code from them at shutdown, and never logs `dropped` (`apps/groundd/Station.cpp:90`, `apps/groundd/Station.cpp:92`).
- **One frame per read.** `SdrRadio::receive` drains up to 1024 bytes (`libs/link/src/SdrRadio.cpp:51`) but `decode` only uses the first sync marker (`libs/telemetry/src/Decoder.cpp:26`), so later frames in the same read are lost without being counted.
- **Dead telemetry.** `sequenceGaps_` is written but never read (`libs/telemetry/src/CcsdsDecoder.cpp:46`) despite `docs/frame-format.md:19`, and `meanSnrDb` averages `snrDb`, which nothing sets (`libs/telemetry/src/Pipeline.cpp:63`, `libs/core/include/orbitkit/core/Frame.h:32`).
- **Replay stall.** `LoopbackRadio::receive` returns 0 for an oversized frame without advancing its cursor (`libs/link/src/LoopbackRadio.cpp:51`), which ends every later `Pipeline::run` at that frame.
