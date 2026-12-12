# Home LLM Cluster Architectures & Thunderbolt 4 Benchmarks (Experimental)

> [!IMPORTANT]
> **Experimental Release (`v0.1.0-alpha.1`)** — All four hardware throughput and KV-capacity datasets below are complete on the two-node reference home cluster (`Desktop Workstation: 2× RTX 5070 Ti 32 GB + 125 GB DDR5 + Gen5 NVMe` linked over one `40 Gb/s` Thunderbolt 4 cable to `Laptop: RTX 5060 8 GB + 62 GB DDR5`).
>
> **Still pending for upcoming releases:**
> - Additional heterogeneous mixed-model end-to-end coding solve-rate runs (`Plan` / `Coder` / `Helper` permutations and LAYA difficulty-threshold sweeps)
> - Full multi-setup coding solve-rate comparisons on **SWE-bench Verified mini**
> - Testing `> 2` machine Thunderbolt topologies

![Turning a Desktop + Laptop Into a 3-GPU Home LLM Cluster Over Thunderbolt 4](assets/cloister_shareable.png)

---

## Three Ways to Run a Desktop + Laptop Home LLM Cluster

When you link a desktop workstation and a laptop with a Thunderbolt 4 cable ([setup guide](thunderbolt.md)), there are three distinct ways to use all 3 GPUs together:

| Home Cluster Setup | How Models Run Across the Link | Unplug-Safe? | Best Use Case |
|---|---|---|---|
| **Way 1 — Role-Split 3-GPU Cluster** *(Cloister default, `s1-split.toml`)* | 3 independent servers: **Planner** on WS GPU 1 (+ DDR5), **Coder** on WS GPU 0, **Helper** on Laptop GPU | **Yes** (fall back to `s2-workstation-alone` or `s4-laptop-alone`) | Multi-agent coding workflows needing large combined `Q8_0` context (**320k–384k** total) and high concurrent throughput (**356 tok/s** @ `16k`, **448 tok/s** @ `8k`) |
| **Way 2 — Laptop Overflow Streams** | 2 independent servers: higher-bit model on Workstation + smaller quant of the same family on Laptop | **Yes** | Adding **+20 to +50 tok/s** of extra parallel MoE worker capacity from an 8 GB laptop without splitting weights across the cable |
| **Way 3 — 40 GB Pooled Virtual GPU (`llama.cpp --rpc`)** | 1 server pooling `32 GB` Workstation + `8 GB` Laptop VRAM over Thunderbolt (`0.28 ms` RTT) | No (pulling the cable drops the pooled server) | Fitting **1.5×–2.7× larger pure-VRAM `Q8_0` KV pools** (`96k → 256k` on Inkling 6-bit, `128k → 256k` on Qwen 4 6-bit, `256k → 384k` on Flint) |

### Measurement Methodology
- **Link:** Direct Thunderbolt 4 IP link (`thunderbolt_net`, `23.5 Gbit/s` measured single-stream TCP, `0.28 ms` RTT, default MTU `1500`; see [thunderbolt.md](thunderbolt.md)).
- **Real uncached code prompts:** Unique randomized source-code slices (`8k` to `240k` input tokens per stream) so prefix caches never inflate prefill or TTFT.
- **100% linear axes & apples-to-apples context lengths:** Every chart uses `0`-origin linear scales at fixed codebase context lengths (`16k` across Ways 1–3; `8k` across the 10-model Workstation Reference).
- **Precision labeling:** Every weight quantization and KV cache quantization (`Q8_0` across `llama.cpp b13146 -kvu` runs; `BF16` on `vLLM TP=2` Flint) is recorded explicitly (`*` denotes sub-4-bit weights).

---

## Way 1 — Role-Split 3-GPU Home Cluster (`Planner + Coder + Helper`)

Cloister's built-in `cloister cluster` architecture assigns each coding-agent role to its own dedicated GPU across the two machines so all three servers decode concurrently without fighting over a single KV cache:
- **Workstation GPU 1 (`16 GB` + `125 GB DDR5` / `Gen5 NVMe`):** Heavy **Planner & Reviewer** model
- **Workstation GPU 0 (`16 GB` + `DDR5`):** Fast **Coder / Writer** model
- **Laptop GPU (`8 GB` + `62 GB DDR5` over Thunderbolt 4):** Dedicated **Helper / Explorer / Compaction** model

Each parallel coding task dispatches **3 simultaneous real-codebase streams** (`1 Plan @ C` + `1 Code @ C` + `1 Helper @ min(C, 32k)` = `3, 6, 12` concurrent streams at `1, 2, 4` parallel tasks):

![Home Cluster Way 1: Splitting Coding Roles Across 3 GPUs vs 1 Workstation Model](assets/cloister_mixture_dashboard.png)

| Cluster Lineup | Role Quantizations (`KV: Q8_0`) | Total Live KV Pool | 8k × 4 tasks (12×) | 16k × 4 tasks (12×) | 32k × 2 tasks (6×) | 64k × 1 task (3×) |
|---|---|---|---|---|---|---|
| **Mix 3:** Qwen4-35B + Inkling-2-Mini + Gemma-4-E4B | Plan: `UD-Q6_K_XL` · Code: `IQ3_S*` (pure VRAM) · Help: `Q4_K_M` | **352k** (`128k+96k+128k`) | **447.5 tok/s** (`415 tasks/h`) | **356.4 tok/s** (`249 tasks/h`) | **221.7 tok/s** (`126 tasks/h`) | **182.0 tok/s** (`64 tasks/h`) |
| **Mix 2:** DeepSeek-V4.1-Flash (763B) + Qwen4-35B + Qwen3.5-4B | Plan: `IQ2_XXS*+IQ4_NL` · Code: `UD-Q4_K_M` · Help: `Q4_K_M` | **352k** (`96k+128k+128k`) | **365.9 tok/s** (`40 tasks/h`) | **308.3 tok/s** (`28 tasks/h`) | — | **126.7 tok/s** (`8 tasks/h`) |
| **Mix 5:** Qwen4-35B + Qwen3.8-27B Dense + Qwen3.5-4B | Plan: `UD-Q6_K_XL` · Code: `Q6_K` · Help: `Q4_K_M` | **352k** (`128k+96k+128k`) | **348.8 tok/s** (`168 tasks/h`) | **288.7 tok/s** (`110 tasks/h`) | **153.9 tok/s** (`60 tasks/h`) | **116.7 tok/s** (`33 tasks/h`) |
| **Mix 1:** Qwen3.8-Flash-Next + Flint-40B + Gemma-4-E4B | Plan: `UD-Q4_K_XL` · Code: `NVFP4` · Help: `Q4_K_M` | **384k** (`128k+128k+128k`) | **325.3 tok/s** (`139 tasks/h`) | **270.6 tok/s** (`80 tasks/h`) | **148.6 tok/s** (`47 tasks/h`) | **116.5 tok/s** (`24 tasks/h`) |
| **Mix 4:** Qwen3.8-Flash-Next + Qwen4-35B + Inkling-2-Mini | Plan: `UD-Q4_K_XL` · Code: `UD-Q4_K_M` · Help: `IQ3_S*` | **320k** (`128k+128k+64k`) | **163.7 tok/s** (`135 tasks/h`) | `123.4 tok/s` (`2 tasks`) | — | **95.7 tok/s** (`22 tasks/h`) |
| **WS Alone (S3):** Flint-40B (`2× 5070 Ti`, Laptop OFF) | All 3 roles: `NVFP4` (`llama.cpp -kvu`) | **256k** | **411.7 tok/s** (`682 tasks/h`) | **316.4 tok/s** (`349 tasks/h`) | **195.1 tok/s** (`151 tasks/h`) | **114.4 tok/s** (`74 tasks/h`) |
| **WS Alone (S3):** Qwen4-35B 6-bit (`2× 5070 Ti`, Laptop OFF) | All 3 roles: `UD-Q6_K_XL` | **128k** | **123.0 tok/s** (`178 tasks/h`) | **`102 tok/s` @ 2 tasks; OOM @ 4 tasks** | **`64 tok/s` @ 1 task; OOM @ 2 tasks** | **EXCEEDS 128k KV (`~161k` req)** |

**Key home-cluster takeaways:**
- **320k–384k live `Q8_0` context headroom:** Every 3-GPU role-split cluster completed `64k` 3-step coding tasks cleanly, whereas 6-bit `Qwen 4` alone on the Workstation (`128k` pure-VRAM KV pool) runs out of KV cache at `16k × 4 tasks`, `32k × 2 tasks`, and `64k × 1 task`.
- **Up to 3.5× faster than 6-bit Workstation alone at `16k`:** `Mix 3` keeps 6-bit `Qwen 4` for planning while offloading coding to pure-VRAM `Inkling` on GPU 0 and helper calls to `Gemma 4` on the Laptop (`356 vs 102 tok/s` at `16k`).
- **Near-zero bus contention (91%–102% of solo speed):** Running two heavy models simultaneously on the Workstation plus a third over Thunderbolt retained `91%–102%` of the three servers' solo 1-stream speeds (Panel C above).

---

## Way 2 — Independent Servers: Workstation + Laptop Overflow Streams

Runs higher-precision weights on the Workstation (`2× 5070 Ti`) while simultaneously routing extra worker streams to a smaller quantization of the same model family on the Laptop (`RTX 5060 8 GB + DDR5`). No model weights cross the cable, so both machines remain completely independent:

![Home Cluster Way 2: Independent Servers — Adding Laptop Streams on Top of the Workstation](assets/cloister_heterogeneous_dashboard.png)

- **Qwen 4 35B-A3B MoE (`WS 6-bit UD-Q6_K_XL` + `Laptop 4-bit UD-Q4_K_M`):** Steady-state capacity grows from `116 tok/s` (Workstation `4×`) to **`166 tok/s` (`+50 tok/s`)** at `8k` and **`151 tok/s` (`+35 tok/s`)** at `16k`.
- **Inkling-2-Mini MoE (`WS 6-bit Q6_K` + `Laptop 3-bit IQ3_S*`):** Steady-state capacity grows from `107 tok/s` to **`130 tok/s` (`+23 tok/s`)** at `8k` and **`119 tok/s` (`+20 tok/s`)** at `16k`.
- **Flint 40B-A2.5B MoE (`WS NVFP4 vLLM TP=2` + `Laptop NVFP4 llama.cpp`):** Steady-state capacity reaches **`746 tok/s` (`703 WS + 43 Laptop`)** at `8k` (`168 tok/s` at `16k`, where `4×16k` exceeds vLLM's `52k` BF16 KV budget on `32 GB` VRAM and queues on the Workstation).
- **Qwen 27B Dense Control (`WS 6-bit Q6_K` + `Laptop 4-bit IQ4_XS`):** Confirms *why* MoE architectures matter for an `8 GB` laptop node — a `27B` dense checkpoint spills heavily to laptop DDR5 and adds only `+4 to +5 tok/s`, whereas `35B–40B` MoE models add **`+20 to +50 tok/s`**.

---

## Way 3 — Pooling All 3 GPUs Into One 40 GB Virtual GPU (`llama.cpp --rpc`)

Pools both Workstation GPUs (`32 GB`) and the Laptop GPU (`8 GB`) into a single `40 GB` VRAM server across Thunderbolt 4 (`ggml-rpc-server`):

![Home Cluster Way 3: Pooling All 3 GPUs Into One 40 GB Virtual GPU (llama.cpp --rpc)](assets/cloister_3gpu_rpc_dashboard.png)

| Model | Weight / KV Quant | WS Alone KV (`32 GB`) | 3-GPU Pooled KV (`40 GB`) | Active VRAM (WS0+WS1+Lap) | Parallel Speed (`@ 16k`) | Deep 1-Stream (Real Code) |
|---|---|---|---|---|---|---|
| **Flint 40B-A2.5B** | `NVFP4` / `Q8_0` | `256k` | **384k (`+50%`)** | `14.4 + 13.7 + 6.5 = 34.7 GB` | **225.4 tok/s** (`8 × 16k`) | **56.9 tok/s** (`1 × 64k`) · **23.5 tok/s** (`1 × 240k`) |
| **Qwen 4 35B-A3B** | `UD-Q4_K_M` / `Q8_0` | `192k` | `128k` *(tested cap)* | `14.4 + 14.4 + 2.4 = 31.2 GB` | **103.8 tok/s** (`4 × 16k`) | **57.7 tok/s** (`1 × 64k`) |
| **Qwen 4 35B-A3B** | `UD-Q6_K_XL` / `Q8_0` | `128k` | **256k (`+100%`)** | `14.4 + 14.3 + 2.8 = 31.5 GB` | **92.1 tok/s** (`8 × 16k`) | **44.6 tok/s** (`1 × 128k`) |
| **Inkling-2-Mini** | `Q6_K` / `Q8_0` | `96k` | **256k (`+167%`)** | `14.5 + 14.5 + 5.1 = 34.1 GB` | **77.0 tok/s** (`8 × 16k`) | **25.9 tok/s** (`1 × 128k`) |
| **Qwen 3.8 27B Dense** | `Q6_K` / `Q8_0` | `128k` | **192k (`+50%`)** | `13.6 + 14.5 + 4.9 = 33.0 GB` | **75.9 tok/s** (`8 × 16k`) | **19.2 tok/s** (`1 × 64k`) · **15.0 tok/s** (`1 × 128k`) |
| **Qwen 3.8 Flash Next** | `UD-Q4_K_XL` / `Q8_0` | `128k` *(hybrid)* | `128k` *(hybrid)* | `14.3 + 14.2 + 6.0 = 34.5 GB` | **39.0 tok/s** (`4 × 16k`) | **14.7 tok/s** (`1 × 64k`) |
| **DeepSeek V4.1 Flash** | `IQ2_XXS*+IQ4_NL` / `Q8_0` | `128k` *(hybrid)* | `128k` *(hybrid)* | `12.2 + 14.4 + 6.1 = 32.7 GB` | **21.2 tok/s** (`4 × 16k`) | **11.0 tok/s** (`1 × 64k`) |

> **Why Cloister defaults to Way 1 instead of Way 3 (`--rpc`):** Pooling VRAM with `--rpc` is genuinely useful when a single `21–30 GB` pure-VRAM checkpoint needs a `192k–384k` `Q8_0` KV pool, and Thunderbolt 4's `0.28 ms` latency keeps multi-stream scaling smooth up to `8×`. For daily home-cluster coding, however, **Way 1** (independent per-GPU role servers managed by `cloister cluster`) delivers **1.5×–3.9× higher aggregate decode speed** (`356 vs 92 tok/s` on 6-bit Qwen 4 workflows at `16k`), comparable total context (`352k–384k`), and **unplug safety**—pulling the Thunderbolt cable never crashes your workstation servers.
