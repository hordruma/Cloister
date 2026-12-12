# Preliminary 2-Node Thunderbolt 4 Cluster Benchmarks (Experimental)

> [!IMPORTANT]
> **Preliminary / Experimental Data** — The throughput and KV-capacity measurements below come from initial hardware stress tests on the two-node reference cluster (`Workstation: 2× RTX 5070 Ti 32 GB + 125 GB DDR5 + Gen5 NVMe` linked over `40 Gb/s Thunderbolt 4` to `Laptop: RTX 5060 8 GB + 62 GB DDR5`).
>
> **Still pending:**
> - Remaining Pass 2 pure-VRAM 2-GPU real-code baseline sweeps
> - Additional heterogeneous mixed-model role combinations (`Plan` / `Build` / `Explore` routing permutations and LAYA threshold sweeps)
> - Full end-to-end multi-setup coding solve-rate comparisons on **SWE-bench Verified mini**

![Cloister 2-Node Thunderbolt 4 Local LLM Cluster Benchmark](assets/cloister_shareable.png)

---

## Methodology

- **Link:** Direct Thunderbolt 4 IP link (`thunderbolt_net`, `23.5 Gbit/s` measured TCP, `0.28 ms` RTT, default MTU `1500`; see [thunderbolt.md](thunderbolt.md)).
- **Prompts:** Real uncached source-code bundles (`8k` to `240k` input tokens per stream, unique randomized slices so prefix caches cannot inflate prefill or TTFT).
- **Concurrency accounting:** Exact sweepline tracking over each stream's `[t_first_token, t_last_token]` window (`N/N SIM` vs `1/N QUEUED`). Sequential queued requests are never summed as parallel decode throughput.
- **Precision labeling:** Every weight quantization and KV cache quantization (`Q8_0` across `llama.cpp b13146 -kvu` runs; `BF16` on `vLLM TP=2` Flint) is recorded explicitly (`*` denotes sub-4-bit weights or 4-bit KV).

---

## Summary Across Cluster Topologies

### 1. Mode 3 — 3-GPU Heterogeneous Multi-Model Mixtures vs Workstation-Only Single-Model (S3)

Assigns each coding-agent role to its own dedicated GPU across the two machines so all three servers decode concurrently without sharing a single KV pool:
- **Workstation GPU 1 (`16 GB` + `125 GB DDR5` / `Gen5 NVMe`):** Heavy `Plan & Review` model
- **Workstation GPU 0 (`16 GB` + `DDR5`):** Fast `Build / Writer` model
- **Laptop GPU (`8 GB` + `62 GB DDR5` over Thunderbolt 4):** Dedicated `Explore / Compaction / Helper` model

Each workflow unit (`1 wf`) dispatches **3 simultaneous real-codebase streams** (`1 Plan @ C` + `1 Build @ C` + `1 Helper @ min(C, 32k)` = `3, 6, 12` concurrent streams at `1, 2, 4 wf`):

| Lineup | Role Quantizations (`KV: Q8_0`) | Total KV Pool | 8k × 4wf (12×) | 16k × 4wf (12×) | 32k × 2wf (6×) | 64k × 1wf (3×) |
|---|---|---|---|---|---|---|
| **Mix 3:** Qwen4-35B + Inkling-2-Mini + Gemma-4-E4B | Plan: `UD-Q6_K_XL` · Build: `IQ3_S*` (pure VRAM) · Help: `Q4_K_M` | **352k** (`128k+96k+128k`) | **447.5 tok/s** (`414.6 wf/h`) | **356.4 tok/s** (`248.8 wf/h`) | **221.7 tok/s** (`125.8 wf/h`) | **182.0 tok/s** (`64.0 wf/h`) |
| **Mix 2:** DeepSeek-V4.1-Flash (763B) + Qwen4-35B + Qwen3.5-4B | Plan: `IQ2_XXS*+IQ4_NL` · Build: `UD-Q4_K_M` · Help: `Q4_K_M` | **352k** (`96k+128k+128k`) | **365.9 tok/s** (`40.3 wf/h`) | **308.3 tok/s** (`27.6 wf/h`) | — | **126.7 tok/s** (`7.7 wf/h`) |
| **Mix 5:** Qwen4-35B + Qwen3.8-27B Dense + Qwen3.5-4B | Plan: `UD-Q6_K_XL` · Build: `Q6_K` · Help: `Q4_K_M` | **352k** (`128k+96k+128k`) | **348.8 tok/s** (`167.8 wf/h`) | **288.7 tok/s** (`109.9 wf/h`) | **153.9 tok/s** (`60.3 wf/h`) | **116.7 tok/s** (`32.6 wf/h`) |
| **Mix 1:** Qwen3.8-Flash-Next + Flint-40B + Gemma-4-E4B | Plan: `UD-Q4_K_XL` · Build: `NVFP4` · Help: `Q4_K_M` | **384k** (`128k+128k+128k`) | **325.3 tok/s** (`139.0 wf/h`) | **270.6 tok/s** (`80.4 wf/h`) | **148.6 tok/s** (`46.8 wf/h`) | **116.5 tok/s** (`23.9 wf/h`) |
| **Mix 4:** Qwen3.8-Flash-Next + Qwen4-35B + Inkling-2-Mini | Plan: `UD-Q4_K_XL` · Build: `UD-Q4_K_M` · Help: `IQ3_S*` | **320k** (`128k+128k+64k`) | **163.7 tok/s** (`135.2 wf/h`) | `123.4 tok/s` (`2wf`) | — | **95.7 tok/s** (`22.1 wf/h`) |
| **WS-Only Base B (S3):** Flint-40B alone (`2× 5070 Ti`, Laptop OFF) | All roles: `NVFP4` (`llama.cpp -kvu`) | **256k** | **411.7 tok/s** (`541.6 wf/h`) | **316.4 tok/s** (`233.6 wf/h`) | **195.1 tok/s** (`123.4 wf/h`) | **114.4 tok/s** (`73.6 wf/h`) |
| **WS-Only Base A (S3):** Qwen4-35B alone (`2× 5070 Ti`, Laptop OFF) | All roles: `UD-Q6_K_XL` | **128k** | **123.0 tok/s** (`177.8 wf/h`) | **EXCEEDS KV (`196k > 128k`)** | **EXCEEDS KV (`194k > 128k`)** | **EXCEEDS KV (`161k > 128k`)** |

**Key preliminary observations:**
- **Aggregate KV pool headroom:** Splitting roles across 3 independent servers yields **320k–384k** total `Q8_0` KV capacity. Every 3-GPU mixture completed `64k` 3-role workflows, whereas `Qwen 4 UD-Q6_K_XL` alone on `2× 5070 Ti` (`128k` unified pool) exhausted KV at `16k × 4wf`, `32k × 2wf`, and `64k × 1wf`.
- **2.3× higher throughput than single-model Qwen 4 Q6:** `Mix 3` keeps 6-bit `Qwen 4 UD-Q6_K_XL` for `Plan/Review` while offloading `Build` to pure-VRAM `Inkling IQ3_S*` on GPU 0 and `Helper` streams to `Gemma 4 E4B` on the laptop GPU — delivering **414.6 vs 177.8 wf/hr** at `8k × 4wf` and **356.4 tok/s** at `16k × 4wf`.
- **Low DDR5 contention on hybrid planners:** Running `Qwen 3.8 Flash Next` (`105 GB`) or `DeepSeek V4.1 Flash` (`233 GB`) on GPU 1 + DDR5/NVMe did not starve GPU 0's MoE writer (`Mix 2` GPU 0 `Qwen 4` scaled from `54.2 tok/s` solo to `96.6 tok/s` under full 3-GPU load).

![Cloister 3-GPU Multi-Model Mixture Benchmark vs Workstation-Only Single-Model S3](assets/cloister_mixture_dashboard.png)

---

### 2. Mode 1 — True 3-GPU 40 GB VRAM Pooling (`llama.cpp --rpc`)

Pools both Workstation GPUs (`32 GB`) and the Laptop GPU (`8 GB`) into a single `40 GB` VRAM budget over Thunderbolt 4 (`ggml-rpc-server`), zero CPU layer spill required on `21–30 GB` checkpoints:

| Model | Weight / KV Quant | 3-GPU Pooled KV | Active VRAM (WS0+WS1+Lap) | Peak Multi-Stream (Real Code) | Deep 1-Stream (Real Code) |
|---|---|---|---|---|---|
| **Flint 40B-A2.5B** | `NVFP4` / `Q8_0` | **384k** | `14.4 + 13.7 + 6.5 = 34.7 GB` | **225.4 tok/s** (`8 × 16k`) | **56.9 tok/s** (`1 × 64k`) · **23.5 tok/s** (`1 × 240k`) |
| **Qwen 4 35B-A3B** | `UD-Q4_K_M` / `Q8_0` | **128k** | `14.4 + 14.4 + 2.4 = 31.2 GB` | **125.0 tok/s** (`8 × 8k`) | **57.7 tok/s** (`1 × 64k`) |
| **Qwen 4 35B-A3B** | `UD-Q6_K_XL` / `Q8_0` | **256k** | `14.4 + 14.3 + 2.8 = 31.5 GB` | **94.4 tok/s** (`8 × 8k`) | **44.6 tok/s** (`1 × 128k`) |
| **Inkling-2-Mini** | `Q6_K` / `Q8_0` | **256k** | `14.5 + 14.5 + 5.1 = 34.1 GB` | **85.6 tok/s** (`8 × 8k`) | **25.9 tok/s** (`1 × 128k`) |
| **Qwen 3.8 27B Dense** | `Q6_K` / `Q8_0` | **192k** | `13.6 + 14.5 + 4.9 = 33.0 GB` | **79.7 tok/s** (`8 × 8k`) | **19.2 tok/s** (`1 × 64k`) · **15.0 tok/s** (`1 × 128k`) |
| **Qwen 3.8 Flash Next** | `UD-Q4_K_XL` / `Q8_0` | **128k** | `14.3 + 14.2 + 6.0 = 34.5 GB` | **39.0 tok/s** (`4 × 16k`) | **14.7 tok/s** (`1 × 64k`) |
| **DeepSeek V4.1 Flash** | `IQ2_XXS*+IQ4_NL` / `Q8_0` | **128k** | `12.2 + 14.4 + 6.1 = 32.7 GB` | **21.2 tok/s** (`4 × 16k`) | **11.0 tok/s** (`1 × 64k`) |

> Note: Cloister's built-in `cloister cluster` manager deliberately runs **independent servers per machine** (no tensor split across cables) so unplugging a laptop or losing a link never crashes a workstation server. Mode 1 (`--rpc`) was benchmarked separately to compare pooled-VRAM vs independent-server trade-offs.

---

### 3. Mode 2 — Same-Family Heterogeneous Precision Dispatch

Runs higher-precision weights on the Workstation (`2× 5070 Ti`) while simultaneously dispatching extra concurrent streams to a smaller quantization of the same model family on the Laptop (`RTX 5060 8 GB + DDR5`), with no tensors crossing the cable:

- **Flint 40B-A2.5B (`WS NVFP4 vLLM TP=2` + `Laptop NVFP4 llama.cpp`):** `WS 703.3 + Lap 43.0 = 746.3 tok/s` combined active decode at `8k` (`WS:4 + Lap:2`; workstation alone peaks at **2,378 tok/s** across `32×` short streams and **688.6 tok/s** across `4 × 8k` real-code streams).
- **Qwen 4 35B-A3B (`WS UD-Q6_K_XL` + `Laptop UD-Q4_K_M`):** **145.3 tok/s** measured simultaneous overlap at `16k` (`WS:4 + Lap:1`, `5/5 SIM`: `WS 115.9 + Lap 30.0`).
- **Inkling-2-Mini (`WS Q6_K` + `Laptop IQ3_S*`):** **126.7 tok/s** at `8k` and **117.3 tok/s** at `16k` (`WS:4 + Lap:2`, `6/6 SIM`).
- **Qwen 27B Dense (`WS 3.8-27B Q6_K` + `Laptop 3.6-27B IQ4_XS`):** **81.8 tok/s** at `8k` and **74.9 tok/s** at `16k` (`WS:4 + Lap:1`, `5/5 SIM`).
