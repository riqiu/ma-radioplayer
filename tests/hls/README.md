# HLS fixtures

Captured 2026-12-12 from live Radioplayer HLS streams, metadata only: no audio.

- `*.m3u8`: master and media playlists as served. Session tokens and ids in the URIs are replaced
  (`token`, zero UUIDs, zero hashes); the structure (absolute or relative URIs) is kept.
- `vrt_segment.ts`: the first 16 KiB of a VRT MPEG-TS segment, reduced to its PAT, PMT and ID3 (stream
  type 0x15) packets.
- `*_tag.bin`: the ID3 tag at byte 0 of a packed-audio (`.aac`) segment; the audio after the tag is cut.

| Prefix | Source | Carries |
|---|---|---|
| `vrt_` | radio.vrtcdn.be (De Tijdloze) | ID3 in TS, `TIT2`/`TPE1`; the station name between songs |
| `triton_ser_`, `triton_tml_` | Triton (SER, Tomorrowland One World Radio) | ID3 at byte 0; `TXXX cue_type` track or ad; `triton_ser_ad_tag.bin`, `triton_tml_ad_tag.bin` are ad tags (`AdEndbreak`, `Adcount 2`, `cue_type=ad`) |
| `jpbg_` | jpbgdigital (93.3 Beach Radio, B 100) | ID3 at byte 0; `#EXTINF comment="<id>-<start>-<seconds>"`; `jpbg_ad_media.m3u8` has an ad break in its playlist |
| `revma_` | revma (Central Radio) | `#EXTINF:<d>,title="…",artist="…"` |
| `nelonen_` | Nelonen (Radio Suomipop) | `#EXTINF:<d>, no desc`, no title |
