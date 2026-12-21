# Python Concurrency Methods for Real-Time Rodent Behavioral CV Analysis

## Context: Current `phonotaxis` Architecture

The current pipeline uses **`threading.Thread`** workers coordinated by a **`QThread`** (`VideoThread`):

```mermaid
graph LR
    CAM["Camera\n(cv2.VideoCapture)"] --> CW["CaptureWorker\n(threading.Thread)"]
    CW -->|SharedFrameBuffer| PW1["ProcessWorker\n(ContourTracker)"]
    CW -->|SharedFrameBuffer| RW["RecordWorker\n(FFMPEG)"]
    PW1 -->|ResultBus| PW2["ProcessWorker\n(LocomotionStrategy)"]
    PW1 -->|ResultBuffer| VT["VideoThread\n(QThread coordinator)"]
    PW2 -->|ResultBuffer| VT
    VT -->|frame_processed signal| GUI["Qt GUI"]
```

**Key constraint**: Python's **GIL (Global Interpreter Lock)** means `threading.Thread` workers only achieve true parallelism when they release the GIL — which OpenCV, NumPy, and I/O operations do. Pure Python code (like the `LocomotionProcessor.process_frame` loop body) runs serially.

---

## Comprehensive Method Comparison

### 1. `threading` (stdlib) — *Currently Used*

| Aspect | Detail |
|--------|--------|
| **Mechanism** | OS threads sharing one process, one GIL |
| **True parallelism** | Only during GIL-releasing C extensions (OpenCV `cv2.*`, NumPy vectorized ops, I/O) |
| **Shared memory** | Native — all threads share the same address space |
| **Latency** | Extremely low (~μs for thread wake via `Event`/`Lock`) |
| **Complexity** | Low — familiar Python objects, no pickling |

**Pros for rodent CV:**
- ✅ Near-zero latency between capture and processing — critical for closed-loop conditioning
- ✅ OpenCV and NumPy already release the GIL for heavy operations (`findContours`, `threshold`, `GaussianBlur`)
- ✅ Direct shared memory — no serialization overhead for frames
- ✅ Qt signal/slot integration is trivial (same process)
- ✅ Current `SharedFrameBuffer` ring buffer pattern is efficient

**Cons:**
- ❌ Pure Python strategy code (kinematics math in `LocomotionProcessor.process_frame`) holds the GIL
- ❌ Adding a heavy ML model (DeepLabCut inference) would block all other Python threads
- ❌ No CPU core affinity — OS scheduler decides thread placement
- ❌ Debugging race conditions is harder than with processes

> [!IMPORTANT]
> **Your current architecture is already well-suited** for the contour-tracking + kinematics workload. The bottleneck only becomes real when you add GPU-heavy inference (pose estimation) or CPU-heavy pure-Python analysis.

---

### 2. `multiprocessing` (stdlib)

| Aspect | Detail |
|--------|--------|
| **Mechanism** | Separate OS processes, each with its own GIL |
| **True parallelism** | Full — each process runs on its own core |
| **Shared memory** | Requires explicit IPC (`multiprocessing.shared_memory`, `Queue`, `Pipe`) |
| **Latency** | Higher (~ms for `Queue.put()`/`get()` due to pickling) |
| **Complexity** | Medium-high — serialization, careful lifecycle management |

**Pros for rodent CV:**
- ✅ True parallelism for CPU-bound Python code (e.g., complex kinematic analysis)
- ✅ Crash isolation — a segfaulting DLC model won't kill your capture process
- ✅ Can pin processes to specific CPU cores via `os.sched_setaffinity()`
- ✅ `multiprocessing.shared_memory.SharedMemory` (Python 3.8+) allows zero-copy frame sharing

**Cons:**
- ❌ **Frame transfer latency**: Pickling a 640×480 grayscale frame via `Queue` takes ~0.5–2ms. At 60fps (16.7ms budget), this is non-trivial
- ❌ Cannot directly emit Qt signals across processes — need a bridge (e.g., `QLocalSocket`, `multiprocessing.Queue` polled by a QThread)
- ❌ `SharedMemory` requires manual lifecycle management (`unlink()`, `close()`)
- ❌ More complex debugging (separate PIDs, separate memory spaces)
- ❌ Process startup cost (~50-200ms) — not suitable for dynamic worker spawning mid-session

> [!TIP]
> **Best hybrid approach**: Keep capture + contour tracking + recording in the main process (threads), and offload heavy ML inference (pose estimation) to a separate process communicating via `SharedMemory` + a lightweight signaling mechanism.

---

### 3. `concurrent.futures` (stdlib)

| Aspect | Detail |
|--------|--------|
| **Mechanism** | High-level wrapper around `threading` or `multiprocessing` |
| **`ThreadPoolExecutor`** | Same as `threading` — GIL-bound for Python code |
| **`ProcessPoolExecutor`** | Same as `multiprocessing` — true parallelism |
| **Latency** | Adds ~5-50μs overhead per `submit()` vs raw threads |

**Pros:**
- ✅ Clean `Future` abstraction for fire-and-forget analysis tasks
- ✅ Automatic worker lifecycle management
- ✅ Good for batch analysis (post-hoc pose estimation on saved frames)

**Cons:**
- ❌ Not designed for continuous streaming pipelines — each `submit()` creates a new task
- ❌ No built-in back-pressure mechanism (your `SharedFrameBuffer` is better)
- ❌ `ProcessPoolExecutor` still has the pickling overhead

> [!NOTE]
> Not recommended as a replacement for your current architecture. Useful as a complement for offloading one-off heavy computations (e.g., submitting a batch of frames for DLC inference).

---

### 4. Cython

| Aspect | Detail |
|--------|--------|
| **Mechanism** | Compiles Python-like code to C extensions |
| **GIL interaction** | Can release GIL with `with nogil:` blocks |
| **Speedup** | 10-100× for numeric loops; ~0× for already-vectorized NumPy code |
| **Shared memory** | Uses C pointers / typed memoryviews — zero-copy |

**Pros for rodent CV:**
- ✅ **GIL release**: Cythonized `process_frame` can run `with nogil:`, enabling true thread-level parallelism for your kinematics code
- ✅ Your codebase is **already designed for this** — `LocomotionState.__slots__`, pre-allocated NumPy buffers, no Python objects in hot path
- ✅ Typed memoryviews (`double[::1]`) give C-speed array access
- ✅ Can call C/C++ libraries directly (OpenCV C++ API, custom CUDA kernels)
- ✅ Incremental adoption — Cythonize one module at a time

**Cons:**
- ❌ Build complexity — requires C compiler, `.pyx` files, `setup.py`/`pyproject.toml` changes
- ❌ Debugging is harder (C stack traces, `cygdb`)
- ❌ Cannot use Python objects inside `nogil` blocks — must restructure to pure C types
- ❌ Platform-specific compilation (need to compile for each OS/arch)

**Concrete example — Cythonizing `LocomotionProcessor`:**

```cython
# locomotion_processor.pyx
cimport numpy as cnp
from libc.math cimport sqrt, atan2, cos, sin, fabs

cdef struct LocomotionStateC:
    double timestamp, x, y, velocity, heading, angular_velocity, orientation
    int points
    bint contingency_met

cdef class LocomotionProcessorCy:
    cdef double[:] buf_timestamps, buf_x, buf_y, buf_velocity
    cdef double prev_x, prev_y, prev_time
    cdef int ptr, count, buffer_size
    
    cpdef LocomotionStateC process_frame(self, double timestamp, 
                                          double cx, double cy) nogil:
        # Entire function runs WITHOUT the GIL
        cdef LocomotionStateC state
        cdef double dx, dy, dt, distance
        # ... pure C math ...
        return state
```

> [!IMPORTANT]
> **Highest-impact, lowest-risk option** for your immediate needs. Cythonizing `LocomotionProcessor.process_frame` and `ContourTracker.__call__` would let all `ProcessWorker` threads run truly in parallel, without changing your threading architecture at all.

---

### 5. Numba

| Aspect | Detail |
|--------|--------|
| **Mechanism** | JIT-compiles Python/NumPy to machine code via LLVM |
| **GIL interaction** | `@njit(nogil=True)` releases GIL during execution |
| **Speedup** | 10-100× for numeric code; first call has ~0.5-2s JIT warmup |
| **CUDA support** | `@cuda.jit` for GPU kernels |

**Pros for rodent CV:**
- ✅ **Zero build step** — just add `@njit` decorators to functions
- ✅ `nogil=True` enables true parallelism in threads (like Cython but no `.pyx` files)
- ✅ Excellent for the kinematics math in `process_frame` — pure numeric code is Numba's sweet spot
- ✅ GPU acceleration via `@cuda.jit` for custom image processing kernels
- ✅ `@njit(cache=True)` avoids recompilation on subsequent runs

**Cons:**
- ❌ **JIT warmup**: First call to a Numba function takes 0.5-2s — could cause frame drops at session start
- ❌ Cannot JIT-compile code that uses Python objects (`cv2` calls, `dict`, `list.append()`)
- ❌ Limited support for classes — `@jitclass` exists but is restrictive
- ❌ Adds a heavy dependency (~200MB for `numba` + `llvmlite`)
- ❌ Not all NumPy functions are supported in nopython mode
- ❌ Debugging JIT errors can be cryptic

**Concrete example — Numba for kinematics:**

```python
from numba import njit

@njit(nogil=True, cache=True)
def compute_kinematics(x, y, prev_x, prev_y, timestamp, prev_time, 
                        orientation, prev_orientation):
    """Pure numeric kinematics — runs without GIL."""
    dt = timestamp - prev_time
    if dt < 0.001:
        return 0.0, 0.0, 0.0  # velocity, heading, angular_velocity
    
    dx = x - prev_x
    dy = y - prev_y
    distance = np.sqrt(dx*dx + dy*dy)
    velocity = distance / dt
    
    heading = np.arctan2(dy, dx) if distance > 0.1 else 0.0
    
    d_orient = orientation - prev_orientation
    d_orient = (d_orient + np.pi/2) % np.pi - np.pi/2
    angular_velocity = abs(d_orient) / dt
    
    return velocity, heading, angular_velocity
```

> [!TIP]
> **Best quick-win for GIL release**: Wrap the numeric core of `process_frame` in a `@njit(nogil=True)` function. No build step, immediate parallelism. Use `cache=True` to avoid JIT warmup on subsequent runs, and call the function once during `__init__` to trigger compilation before the session starts.

---

### 6. IronPython

| Aspect | Detail |
|--------|--------|
| **Mechanism** | Python implementation on .NET CLR (no GIL!) |
| **GIL** | **No GIL** — true thread-level parallelism for all Python code |
| **Compatibility** | Python 2.7 only (IronPython 2.x); IronPython 3 is in development but incomplete |

**Pros:**
- ✅ No GIL — all threads run truly in parallel
- ✅ Excellent .NET interop (if you use Windows/.NET ecosystem)

**Cons:**
- ❌ **Does not support CPython C extensions** — `cv2`, `numpy`, `h5py`, `PyQt6` will NOT work
- ❌ Effectively Python 2.7 — your codebase uses f-strings, type hints, dataclasses
- ❌ No scientific Python ecosystem (no NumPy, SciPy, OpenCV, DeepLabCut, SLEAP)
- ❌ Extremely small community, minimal maintenance

> [!CAUTION]
> **Not viable for this project.** IronPython cannot run any of your dependencies (OpenCV, NumPy, PyQt6, h5py). It is fundamentally incompatible with the scientific Python ecosystem required for rodent behavioral CV.

---

### 7. `ctypes` / `cffi` — Custom C/C++ Extensions

| Aspect | Detail |
|--------|--------|
| **Mechanism** | Call compiled C/C++ shared libraries from Python |
| **GIL interaction** | C code runs without GIL (must explicitly release via `Py_BEGIN_ALLOW_THREADS`) |
| **Speedup** | Maximum — native C/C++ performance |

**Pros for rodent CV:**
- ✅ Maximum performance — can call optimized C++ OpenCV API directly
- ✅ Full GIL release during C execution
- ✅ Can integrate CUDA/TensorRT inference directly
- ✅ Platform libraries (e.g., V4L2 on Linux for low-latency capture)

**Cons:**
- ❌ Highest development complexity — write and maintain C/C++ code
- ❌ Memory management bugs (segfaults, leaks) are easy to introduce
- ❌ Must handle type marshaling manually
- ❌ Separate build toolchain required

> [!NOTE]
> Overkill for your current needs, but relevant if you ever need to write custom CUDA inference kernels or integrate a C++ real-time tracking library.

---

### 8. `asyncio` — Cooperative Multitasking

| Aspect | Detail |
|--------|--------|
| **Mechanism** | Single-threaded event loop with `async`/`await` |
| **True parallelism** | None — cooperative scheduling within one thread |

**Pros:**
- ✅ Excellent for I/O-bound coordination (network, file I/O)
- ✅ No race conditions by design (single thread)

**Cons:**
- ❌ **Cannot parallelize CPU-bound work** — useless for CV processing
- ❌ Blocking calls (OpenCV `cap.read()`, `findContours()`) would freeze the event loop
- ❌ Does not integrate well with Qt's event loop (they compete)

> **Not recommended** for any part of this pipeline.

---

### 9. `torch.multiprocessing` / `JAX` pmap — ML-Specific

| Aspect | Detail |
|--------|--------|
| **Mechanism** | PyTorch's fork of `multiprocessing` with CUDA tensor sharing |
| **Use case** | Sharing GPU tensors between processes without copying |

**Pros for rodent CV:**
- ✅ Zero-copy GPU tensor sharing between inference process and main process
- ✅ Essential if running DeepLabCut-Live or SLEAP-Live inference on GPU
- ✅ `torch.multiprocessing.set_start_method('spawn')` avoids CUDA fork issues

**Cons:**
- ❌ Only useful if using PyTorch-based models
- ❌ Adds PyTorch as a dependency (~2GB)
- ❌ Complex GPU memory management across processes

---

## Summary Comparison Table

| Method | True Parallelism | GIL-Free | Frame Latency | Build Step | Ecosystem Compat | Recommended For |
|--------|:---:|:---:|:---:|:---:|:---:|---|
| **`threading`** | Partial¹ | No | ~μs | No | ✅ Full | Current pipeline ✅ |
| **`multiprocessing`** | ✅ Full | N/A² | ~1-2ms | No | ✅ Full | Heavy ML inference |
| **Cython** | ✅ (`nogil`) | Yes | ~μs | Yes | ✅ Full | Kinematics hot path |
| **Numba** | ✅ (`nogil=True`) | Yes | ~μs³ | No | ⚠️ Partial | Numeric functions |
| **IronPython** | ✅ Full | N/A | N/A | No | ❌ None | **Not viable** |
| **ctypes/cffi** | ✅ Full | Yes | ~μs | Yes (C) | ✅ Full | Custom C kernels |
| **asyncio** | ❌ None | No | N/A | No | ⚠️ | **Not recommended** |
| **torch.mp** | ✅ Full | N/A | ~μs (GPU) | No | ⚠️ PyTorch | GPU model inference |

¹ Parallel for C extensions (OpenCV, NumPy), serial for pure Python  
² Separate processes = separate GILs  
³ After JIT warmup  

---

## Architecture Recommendations for Your Use Case

### Tier 1: Immediate (No Architecture Change)

**Numba `@njit(nogil=True)` on hot-path functions**

Refactor `LocomotionProcessor.process_frame` to extract the pure-numeric core into a standalone `@njit` function. This gives you GIL-free execution of kinematics in the existing `threading.Thread` workers. No architecture change needed.

```python
# In locomotion_processor.py
from numba import njit

@njit(nogil=True, cache=True)
def _compute_kinematics_core(x, y, prev_x, prev_y, t, prev_t, 
                              orient, prev_orient, 
                              vel_thresh, omega_min, omega_max,
                              current_pts, growth, shrink):
    # All pure numeric — runs without GIL
    ...
    return velocity, heading, angular_velocity, contingency_met, new_points

class LocomotionProcessor:
    def process_frame(self, timestamp, centroid, orientation=0.0):
        # Lightweight Python wrapper that calls the JIT'd core
        vel, heading, omega, met, pts = _compute_kinematics_core(...)
        # Write to buffers (NumPy — also GIL-free)
        ...
```

**Estimated effort**: 1-2 hours  
**Impact**: All `ProcessWorker` threads can compute kinematics truly in parallel

---

### Tier 2: Medium-Term (Hybrid Threading + Multiprocessing)

**Separate process for ML inference (DeepLabCut-Live / SLEAP)**

```mermaid
graph TB
    subgraph "Main Process (threads)"
        CAM[CaptureWorker] --> PW1[ContourTracker]
        CAM --> RW[RecordWorker]
        PW1 -->|ResultBus| PW2[LocomotionStrategy]
        PW1 --> VT[VideoThread → Qt GUI]
    end
    
    subgraph "Inference Process (separate GIL)"
        CAM -->|SharedMemory| INF[PoseEstimationWorker]
        INF -->|SharedMemory| PW3[BehaviorSegmentation]
    end
    
    INF -->|multiprocessing.Queue| PW2
    PW3 -->|multiprocessing.Queue| VT
```

Key design decisions:
- Frame data shared via `multiprocessing.shared_memory.SharedMemory` (zero-copy)
- Signaling via lightweight `multiprocessing.Event` or `Pipe` (not `Queue` for frames)
- Inference process runs its own event loop, GPU context stays in one process
- Results flow back via `Queue` (small dicts, not frames — low serialization cost)

**Estimated effort**: 1-2 weeks  
**Impact**: Can run DLC/SLEAP at 30+ fps alongside contour tracking at 60fps without interference

---

### Tier 3: Long-Term (Cython Compilation)

**Cythonize the entire processing pipeline**

Your codebase is already structured for this (typed `__slots__`, pre-allocated buffers, no-GUI separation). Full Cython compilation of `sharedbuffer.py`, `resultbus.py`, `videoworkers.py`, and `locomotion_processor.py` would:

- Give C-speed buffer operations
- Enable `nogil` throughout the pipeline
- Allow direct C++ OpenCV API calls (bypass Python wrapper overhead)

**Estimated effort**: 2-4 weeks  
**Impact**: ~10-50× speedup on pure-Python sections, true multi-core utilization with threads

---

## Real-Time Pose Estimation Considerations

### DeepLabCut-Live
- Runs PyTorch/TensorFlow inference on GPU
- **Latency**: ~5-15ms per frame on RTX 3060+ (sufficient for 60fps)
- **Integration**: Best in a separate `multiprocessing.Process` with GPU context
- Returns keypoints as small NumPy arrays — fast to serialize

### SLEAP
- Similar GPU inference profile to DLC
- Built-in multi-animal support
- **Integration**: Same separate-process pattern as DLC

### Key latency budget at 60fps:

```
Total frame budget:    16.67ms
├─ Capture + copy:      ~0.5ms
├─ Contour tracking:    ~1-3ms  (OpenCV, GIL-free)
├─ Kinematics:          ~0.1ms  (with Numba/Cython, GIL-free)
├─ Pose estimation:     ~5-15ms (GPU, separate process)
├─ Behavior segment:    ~1-5ms  (depends on model)
├─ Recording (FFMPEG):  ~0.5ms  (I/O, GIL-free)
└─ Qt display:          ~1-2ms  (main thread)
```

> [!IMPORTANT]
> At 60fps, you have 16.67ms per frame. Contour tracking + kinematics easily fits. Pose estimation takes 5-15ms — this MUST run in a separate process or the GIL will cause frame drops in other workers. The key insight is that **pose estimation doesn't need to run on every frame** — running at 30fps (every other frame) is sufficient for behavioral conditioning, and this halves the GPU load.

---

## Recommendation Summary

| Priority | Action | Method | Effort | Risk |
|----------|--------|--------|--------|------|
| 🟢 **Now** | JIT kinematics core | Numba `@njit(nogil=True)` | 1-2 hrs | Very low |
| 🟡 **Soon** | Separate inference process | `multiprocessing` + `SharedMemory` | 1-2 weeks | Low |
| 🔵 **Later** | Compile processing pipeline | Cython | 2-4 weeks | Medium |
| ⚪ **Optional** | GPU-shared tensors | `torch.multiprocessing` | 1 week | Medium |

> [!TIP]
> **Start with Numba `@njit(nogil=True)`** on the kinematics core. It requires zero architecture changes, no build step, and immediately unlocks true parallelism for your existing `threading.Thread` workers. Then add a separate process for ML inference when you're ready to integrate pose estimation.
