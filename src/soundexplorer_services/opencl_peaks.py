"""Windows OpenCL session and true-peak screening, owned by one worker thread."""

import ctypes as ct
import logging
from contextlib import ExitStack

import numpy as np

from soundexplorer_core.analysis import _PEAK_RADIUS, MAX_TRANSFORM_SAMPLES, _peak_kernels
from soundexplorer_services.opencl_features import FeatureKernels, prepare_feature_inputs

_PTR = ct.c_void_p
_UINT = ct.c_uint32
_BITS = ct.c_uint64
_SIZE = ct.c_size_t
_TILE = 128
_BUFFER_BYTES = MAX_TRANSFORM_SAMPLES * 4

# Report the largest sample or interpolated magnitude per tile. Never use
# driver arithmetic for the persisted value. Include a halo on split uploads.
_SOURCE = b"""
#pragma OPENCL EXTENSION cl_khr_fp64 : enable
#pragma OPENCL FP_CONTRACT OFF
__kernel void peaks(__global const float *audio, __constant double *taps,
                    __global double *out, int frames, int channels, int start, int count) {
    int i = get_global_id(0), lane = get_local_id(0);
    __local double values[128];
    double best = 0;
    int invalid = 0;
    for (int ch = 0; ch < channels; ++ch) {
        double a = 0, b = 0, c = 0;
        #pragma unroll
        for (int j = 0; j < 25; ++j) {
            int k = start + i + j - 12;
            double v = (k >= 0 && k < frames) ? audio[k * channels + ch] : 0;
            invalid |= !isfinite(v);
            if (j == 12) best = fmax(best, fabs(v));
            a += v * taps[24-j];
            b += v * taps[49-j];
            c += v * taps[74-j];
        }
        best = fmax(best, fmax(fabs(a), fmax(fabs(b), fabs(c))));
    }
    values[lane] = i < count ? (invalid ? INFINITY : best) : 0;
    for (int stride = 64; stride > 0; stride >>= 1) {
        barrier(CLK_LOCAL_MEM_FENCE);
        if (lane < stride) values[lane] = fmax(values[lane], values[lane + stride]);
    }
    if (!lane) out[get_group_id(0)] = values[0];
}
"""


def _check(code):
    if code:
        raise RuntimeError(f"OpenCL status {code}")


def _upload_frames(channels):
    return (_BUFFER_BYTES // (4 * channels) - 2 * _PEAK_RADIUS) // _TILE * _TILE


def _device_rank(unified, units, memory):
    # Some drivers omit the deprecated HOST_UNIFIED_MEMORY property.
    # Retain those candidates ahead of known shared-memory adapters.
    tier = 1 if unified is None else (0 if unified else 2)
    return tier, units, memory


class OpenCLPeaks:
    def __init__(self):
        # LOAD_LIBRARY_SEARCH_SYSTEM32. Use the machine's ICD loader only.
        self._cl = ct.WinDLL("OpenCL.dll", winmode=0x800)
        self._resources = ExitStack()
        self._features = None
        try:
            self._setup()
        except Exception:
            self.close()
            raise

    def close(self):
        self._features = None
        self._resources.close()

    def _function(self, name, *arguments, result=ct.c_int):
        function = getattr(self._cl, "cl" + name)
        function.argtypes = arguments
        function.restype = result
        return function

    def _create(self, kind, signature, *args, release=None, resources=None):
        destroy = self._function("Release" + (release or kind), _PTR)
        create = self._function("Create" + kind, *signature, _PTR, result=_PTR)
        status = ct.c_int()
        handle = _PTR(create(*args, ct.byref(status)))
        _check(status.value)
        if not handle:
            raise RuntimeError("Null OpenCL handle")
        (resources or self._resources).callback(destroy, handle)
        return handle

    def _devices(self):
        platforms = self._function("GetPlatformIDs", _UINT, _PTR, _PTR)
        devices = self._function("GetDeviceIDs", _PTR, _BITS, _UINT, _PTR, _PTR)
        info = self._function("GetDeviceInfo", _PTR, _UINT, _SIZE, _PTR, _PTR)
        count = _UINT()
        _check(platforms(0, None, ct.byref(count)))
        ids = (_PTR * count.value)()
        _check(platforms(len(ids), ids, None))
        for platform in ids:
            if devices(platform, 4, 0, None, ct.byref(count)):  # CL_DEVICE_TYPE_GPU
                continue
            cards = (_PTR * count.value)()
            if devices(platform, 4, len(cards), cards, None):
                continue
            for card in cards:
                def query(key, value):
                    _check(info(card, key, ct.sizeof(value), ct.byref(value), None))
                    return value.value

                def optional(key, value, default):
                    try:
                        return query(key, value)
                    except RuntimeError:
                        return default

                name = optional(0x102B, ct.create_string_buffer(512), b"Unknown").decode(errors="replace")
                if optional(0x1001, _UINT(), 0) == 0x1002:  # CL_DEVICE_VENDOR_ID, AMD
                    board = optional(0x4038, ct.create_string_buffer(512), b"").decode(errors="replace").strip()
                    if board and board != name:
                        name = f"{board} ({name})"
                name = " ".join(name.split())[:160]
                unified = optional(0x1035, _UINT(), None)
                units = optional(0x1002, _UINT(), 0)
                memory = optional(0x101F, _BITS(), 0)
                fp64 = bool(optional(0x1032, _BITS(), 0))
                logging.getLogger("soundexplorer.analysis").info(
                    "GPU candidate name=%s unified=%s units=%d memory_mib=%d fp64=%s",
                    name, unified, units, memory >> 20, fp64,
                )
                if fp64:
                    yield _device_rank(unified, units, memory), name, card

    def _setup(self):
        rank, self.name, card = max(self._devices(), key=lambda item: item[0])
        self.memory_type = ("shared", "unknown", "dedicated")[rank[0]]
        device = _PTR(card)
        ctx = self._create("Context", [_PTR, _UINT, _PTR, _PTR, _PTR], None, 1, ct.byref(device), None, None)
        self._context, self._card = ctx, device
        self._queue = self._create("CommandQueue", [_PTR, _PTR, _BITS], ctx, device, 0)
        program = self.program(_SOURCE)
        self._kernel = self.kernel(program, b"peaks")
        self._argument = self._function("SetKernelArg", _PTR, _UINT, _SIZE, _PTR)
        self._dispatch = self._function("EnqueueNDRangeKernel", _PTR, _PTR, _UINT, _PTR, _PTR, _PTR, _UINT, _PTR, _PTR)
        transfer = (_PTR, _PTR, _UINT, _SIZE, _SIZE, _PTR, _UINT, _PTR, _PTR)
        self._write = self._function("EnqueueWriteBuffer", *transfer)
        self._read = self._function("EnqueueReadBuffer", *transfer)
        taps = np.stack(_peak_kernels())
        self._input = self.buffer(_BUFFER_BYTES)
        weights = self.buffer(taps.nbytes)
        self._output = self.buffer(_BUFFER_BYTES // 4 // _TILE * 8)
        self.upload(weights, taps)
        self._peak_shape = None
        for index, value in enumerate((self._input, weights, self._output)):
            self.set_arg(self._kernel, index, value)

    def program(self, code, resources=None):
        source = ct.c_char_p(code)
        program = self._create(
            "ProgramWithSource", [_PTR, _UINT, _PTR, _PTR], self._context, 1, ct.byref(source), None,
            release="Program", resources=resources,
        )
        build = self._function("BuildProgram", _PTR, _UINT, _PTR, _PTR, _PTR, _PTR)
        _check(build(program, 1, ct.byref(self._card), None, None, None))
        return program

    def buffer(self, size, resources=None):
        return self._create(
            "Buffer", [_PTR, _BITS, _SIZE, _PTR], self._context, 1, size, None, release="MemObject", resources=resources
        )

    def kernel(self, program, name, resources=None):
        return self._create("Kernel", [_PTR, ct.c_char_p], program, name, resources=resources)

    def set_arg(self, kernel, index, value):
        if isinstance(value, int):
            value = ct.c_int(value)
        _check(self._argument(kernel, index, ct.sizeof(value), ct.byref(value)))

    def launch(self, kernel, groups, width):
        size, group = _SIZE(groups * width), _SIZE(width)
        _check(self._dispatch(self._queue, kernel, 1, None, ct.byref(size), ct.byref(group), 0, None, None))

    def upload(self, target, samples):
        # Blocking transfers only on this dedicated thread. The host array
        # can be released immediately even if kernel submission fails.
        _check(self._write(self._queue, target, 1, 0, samples.nbytes, samples.ctypes.data, 0, None, None))

    def download(self, source, dest):
        _check(self._read(self._queue, source, 1, 0, dest.nbytes, dest.ctypes.data, 0, None, None))

    def prepare_features(self, inputs=None):
        # Failure of the larger kernels must not disable the peak kernel.
        try:
            with ExitStack() as resources:
                table, probe, reference = inputs.result() if inputs is not None else prepare_feature_inputs()
                features = FeatureKernels(self, self._input, resources, table)
                features.self_test(self._input, probe, reference)
                self._feature_resources = resources.pop_all()
            self._resources.callback(self._feature_resources.close)
            self._features = features
        except Exception as error:
            logging.getLogger("soundexplorer.analysis").warning(
                "GPU transforms unavailable (%s), retaining peak screening", type(error).__name__
            )

    def can_transform(self, data, rate):
        # Split uploads leave only the final chunk in the input buffer.
        return (
            self._features is not None
            and len(data) <= _upload_frames(data.shape[1])
            and FeatureKernels.supports(data, rate)
        )

    def analyze(self, data, rate, cancelled):
        peaks = self.screen(data, cancelled)
        if peaks is None or cancelled():
            return None
        if not self.can_transform(data, rate):
            return peaks, None
        try:
            return peaks, self._features.run(data, rate)
        except Exception as error:
            self._features = None
            self._feature_resources.close()
            logging.getLogger("soundexplorer.analysis").warning(
                "GPU transforms failed (%s), retaining peak screening", type(error).__name__
            )
            return peaks, None

    def screen(self, data, cancelled):
        channels = data.shape[1]
        step = _upload_frames(channels)
        peaks = np.empty((len(data) + _TILE - 1) // _TILE, dtype=np.float64)
        for start in range(0, len(data), step):
            if cancelled():
                return None
            end = min(start + step, len(data))
            left = max(0, start - _PEAK_RADIUS)
            source = data[left : end + _PEAK_RADIUS]
            dest = peaks[start // _TILE : (end + _TILE - 1) // _TILE]
            self.upload(self._input, source)
            shape = len(source), channels, start - left, end - start
            if shape != self._peak_shape:
                for index, value in enumerate(shape, 3):
                    self.set_arg(self._kernel, index, value)
                self._peak_shape = shape
            self.launch(self._kernel, len(dest), _TILE)
            self.download(self._output, dest)
        return peaks
