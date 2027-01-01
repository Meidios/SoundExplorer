"""Double-precision OpenCL feature transforms on the existing analysis device."""

import ctypes as ct

import numpy as np

from soundexplorer_core.analysis import (
    _K_BLOCK,
    _K_FFT,
    FeatureTransforms,
    _k_block,
    _k_response,
    _spectral_window,
    compute_features,
)

# Bound the scratch allocation independently of the number of files.
_MAX_FFT = 524288
_SCRATCH = 32 * 1024 * 1024
_GROUP = 256

_SOURCE = f"""
#define ROOTS {_MAX_FFT}
#define K_FFT {_K_FFT}
#define GROUP {_GROUP}
""".encode("ascii") + b"""
#pragma OPENCL EXTENSION cl_khr_fp64 : enable
#pragma OPENCL FP_CONTRACT OFF
#define LOCAL 2048

inline double2 mul(double2 a, double2 b) {
    return (double2)(a.x*b.x - a.y*b.y, a.x*b.y + a.y*b.x);
}

inline uint reverse_bits(uint x, int bits) {
    x = ((x & 0x5555) << 1) | ((x >> 1) & 0x5555);
    x = ((x & 0x3333) << 2) | ((x >> 2) & 0x3333);
    x = ((x & 0x0f0f) << 4) | ((x >> 4) & 0x0f0f);
    return (((x & 255) << 8) | (x >> 8)) >> (16-bits);
}

// Forward decimation in frequency leaves bins in bit-reversed order.
// Inverse decimation in time consumes that same order. Each group holds
// 2048 complex values, with 'stride' independent interleaved transforms.
inline void transform(__local double2 *x, __global const double2 *roots,
                      int span, int stride, int inverse) {
    for (int h = inverse ? stride : span/2; h >= stride && h < span; h = inverse ? h*2 : h/2) {
        barrier(CLK_LOCAL_MEM_FENCE);
        for (int p = get_local_id(0); p < LOCAL/2; p += GROUP) {
            int j = p & (h-1);
            int i = 2*p - j;
            double2 w = roots[(j & -stride) * (ROOTS/(2*h))];
            double2 a = x[i], b = x[i+h];
            if (inverse) {
                w.y = -w.y;
                b = mul(b, w);
                x[i] = a + b;
                x[i+h] = a - b;
            } else {
                x[i] = a + b;
                x[i+h] = mul(a - b, w);
            }
        }
    }
    barrier(CLK_LOCAL_MEM_FENCE);
}

inline double downmix(__global const float *audio, int i, int channels) {
    // Match NumPy's pairwise sum at eight channels, including cancellation.
    if (channels == 8) {
        double8 x = convert_double8(vload8(i, audio));
        return (((x.s0+x.s1)+(x.s2+x.s3))+((x.s4+x.s5)+(x.s6+x.s7))) / 8;
    }
    double value = 0;
    for (int ch=0; ch<channels; ++ch) value += (double)audio[i*channels+ch];
    return value / channels;
}

// The long FFT has 256 columns. The outer passes transform rows of
// strided samples, the middle pass performs the 256-point transforms.
// Pack two real channels into one complex convolution with a real IR.
__kernel void outer_fft(__global const float *audio, __global const double2 *roots,
                        __global double2 *work, __global double *out,
                        int4 shape, int harmonic, int inverse) {
    __local double2 x[LOCAL];
    int frames=shape.x, channels=shape.y, rate=shape.z;
    int bits = harmonic ? shape.w : 15;
    int n = 1 << bits;
    int lanes = LOCAL*256/n;
    int batch = get_group_id(0)/(n/LOCAL);
    int col = (get_group_id(0) % (n/LOCAL))*lanes;
    int pairs = (channels+1)/2;
    int ch = (batch % pairs)*2;
    int step = harmonic ? 0 : shape.w;
    int base = (batch/pairs)*step;
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP) {
        int a = col + (i & (lanes-1));
        int b = i/lanes;
        int k = b*256 + a;
        double2 value = 0;
        if (inverse) {
            int l = reverse_bits(b, bits-8);
            double2 w = roots[(a*l)*(ROOTS/n)];
            w.y = -w.y;
            value = mul(work[batch*n+k], w);
        } else if (harmonic) {
            if (k < min(rate,frames)) value.x = downmix(audio,k,channels);
        } else if (k<step && base+k<frames) {
            int pos = (base+k)*channels + ch;
            value.x = audio[pos];
            if (ch+1<channels) value.y = audio[pos+1];
        }
        x[i] = value;
    }
    transform(x, roots, LOCAL, lanes, inverse);
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP) {
        int a = col + (i & (lanes-1));
        int b = i/lanes;
        int k = b*256 + a;
        if (!inverse) {
            int l = reverse_bits(b, bits-8);
            work[batch*n+k] = mul(x[i], roots[(a*l)*(ROOTS/n)]);
        } else if (harmonic) {
            if (k < rate/50) out[1025+k] = x[i].x/n;
        } else {
            work[batch*n+k] = x[i]/n;
        }
    }
}

__kernel void inner_fft(__global const double2 *roots, __global const double2 *response,
                        __global double2 *work, int harmonic) {
    __local double2 x[LOCAL];
    int start = get_group_id(0)*LOCAL;
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP) x[i] = work[start+i];
    transform(x, roots, 256, 1, 0);
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP) {
        double2 z = x[i];
        if (harmonic) {
            x[i] = (double2)(dot(z,z),0);
        } else {
            int f = reverse_bits((start+i) & (K_FFT-1), 15);
            double2 w = response[min(f,K_FFT-f)];
            if (f > K_FFT/2) w.y = -w.y;
            x[i] = mul(z, w);
        }
    }
    transform(x, roots, 256, 1, 1);
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP) work[start+i] = x[i];
}

// Overlap-add at the exact CPU block boundaries before squaring.
// The two loudness gates are still evaluated by the CPU.
__kernel void energies(__global const double2 *work, __global double *out, int4 shape, int block, int hop) {
    __local double2 total[GROUP];
    int tid = get_local_id(0), group = get_group_id(0);
    int channels = shape.y, pairs = (channels+1)/2;
    int pair = group % pairs, gate = group / pairs, step = shape.w;
    double2 sum = 0;
    for (int i=tid; i<block; i+=GROUP) {
        int frame = gate*hop+i;
        int offset = frame % step;
        int batch = frame/step;
        int pos = (batch*pairs+pair)*K_FFT+offset;
        double2 v = work[pos];
        if (batch && offset < K_FFT-step) v += work[pos-pairs*K_FFT+step];
        sum += v*v;
    }
    total[tid]=sum;
    for (int h=GROUP/2; h; h/=2) {
        barrier(CLK_LOCAL_MEM_FENCE);
        if (tid<h) total[tid]+=total[tid+h];
    }
    if (!tid) {
        int dest = 1025 + shape.z/50 + gate*channels + 2*pair;
        out[dest] = total[0].x/block;
        if (2*pair+1 < channels) out[dest+1] = total[0].y/block;
    }
}

__kernel void spectra(__global const float *audio, __global const double2 *roots,
                      __global const double *window, __global double *work, int4 shape) {
    __local double2 x[LOCAL];
    int frame = get_group_id(0);
    for (int i=get_local_id(0); i<LOCAL; i+=GROUP)
        x[i]=(double2)(downmix(audio,frame*1024+i,shape.y)*window[i],0);
    transform(x, roots, LOCAL, 1, 0);
    for (int i=get_local_id(0); i<1025; i+=GROUP) {
        double2 z = x[reverse_bits(i,11)];
        work[frame*1025+i] = sqrt(dot(z,z));
    }
}

__kernel void sum_spectra(__global const double *work, __global double *out, int count) {
    int i=get_global_id(0);
    if (i>=1025) return;
    double sum = 0;
    for (int j=0; j<count; j+=32) {
        double batch = 0;
        for (int k=j; k<min(count,j+32); ++k) batch+=work[k*1025+i];
        sum += batch;
    }
    out[i]=sum;
}
"""


def prepare_feature_inputs():
    """CPU-only work that can overlap driver context creation."""
    # Include both sides of the overlap and both members of a packed pair.
    data = np.zeros((48000, 2), dtype=np.float32)
    data[_K_BLOCK - 20 : _K_BLOCK + 3] = [0.75, -0.25]
    data[300:310] = [-0.25, 0.125]
    data[540:550] = [-0.25, 0.125]
    # Warm the shared 48 kHz K response before the first CPU decodes reach it.
    reference = compute_features(data, 48000).valid_values()
    table = np.exp((-2j * np.pi / _MAX_FFT) * np.arange(_MAX_FFT))
    return table, data, reference


class FeatureKernels:
    """Reusable FFT scratch and coefficient tables on the peak worker's queue."""

    def __init__(self, device, audio, resources, table):
        self.device = device
        self._rate = None
        program = device.program(_SOURCE, resources)

        def buffer(size):
            return device.buffer(size, resources)

        def kernel(name, *buffers):
            handle = device.kernel(program, name, resources)
            for index, arg in enumerate(buffers):
                device.set_arg(handle, index, arg)
            return handle

        roots = buffer(table.nbytes)
        device.upload(roots, table)
        window = buffer(2048 * 8)
        device.upload(window, _spectral_window(2048))
        self._response = buffer((_K_FFT // 2 + 1) * 16)
        work = buffer(_SCRATCH)
        out = self._out = buffer(8192 * 8)
        # Kernel arguments belong to a particular kernel instance. Reuse
        # the six fixed FFT passes without rebinding flags on every clip.
        self._passes = []
        self._shape = None
        for harmonic in (0, 1):
            forward = kernel(b"outer_fft", audio, roots, work, out)
            inverse = kernel(b"outer_fft", audio, roots, work, out)
            inner = kernel(b"inner_fft", roots, self._response, work, harmonic)
            for direction, handle in enumerate((forward, inverse)):
                device.set_arg(handle, 5, harmonic)
                device.set_arg(handle, 6, direction)
            self._passes.append((forward, inner, inverse))
        self._energies = kernel(b"energies", work, out)
        self._spectra = kernel(b"spectra", audio, roots, window, work)
        self._sum = kernel(b"sum_spectra", work, out)

    def self_test(self, audio, data, reference):
        self.device.upload(audio, data)
        transforms = self.run(data, 48000)
        if transforms is None:
            raise ValueError("No GPU self-test result")
        actual = compute_features(data, 48000, transform_result=lambda: transforms).valid_values()
        if reference != actual:
            raise ValueError("GPU transform self-test failed")

    def _launch(self, kernel, groups):
        self.device.launch(kernel, groups, _GROUP)

    def _transform(self, harmonic, groups):
        for kernel in self._passes[harmonic]:
            self._launch(kernel, groups)

    @staticmethod
    def supports(data, rate):
        return FeatureKernels.supports_shape(*data.shape, rate)

    @staticmethod
    def supports_shape(frames, channels, rate):
        if not 16000 <= rate <= 192000 or frames < max(16384, round(rate * 0.4)):
            return False
        step = _k_block(rate)
        batches = ((frames + step - 1) // step) * ((channels + 1) // 2)
        return batches * _K_FFT * 16 <= _SCRATCH

    def run(self, data, rate):
        """Process the complete clip already uploaded for peak screening."""
        if not self.supports(data, rate):
            return None
        frames, channels = data.shape
        bits = (2 * min(frames, rate) - 1).bit_length()
        frames_fft = 1 + (frames - 2048) // 1024
        block, hop = round(rate * 0.4), round(rate * 0.1)
        gates = 1 + (frames - block) // hop
        step, pairs = _k_block(rate), (channels + 1) // 2
        batches = ((frames + step - 1) // step) * pairs
        count = 1025 + rate // 50 + gates * channels
        if not (15 <= bits <= 19 and gates > 0 and count <= 8192):
            return None
        if max(batches * _K_FFT * 16, frames_fft * 1025 * 8) > _SCRATCH:
            return None
        dev = self.device
        if self._rate != rate:
            dev.upload(self._response, _k_response(rate))
            self._rate = rate
        if self._shape != (frames, channels, rate):
            shape = (ct.c_int * 4)(frames, channels, rate, step)
            dev.set_arg(self._energies, 2, shape)
            dev.set_arg(self._energies, 3, block)
            dev.set_arg(self._energies, 4, hop)
            for (forward, _, inverse), value in zip(self._passes, (step, bits), strict=True):
                shape[3] = value
                dev.set_arg(forward, 4, shape)
                dev.set_arg(inverse, 4, shape)
            dev.set_arg(self._spectra, 4, shape)
            dev.set_arg(self._sum, 2, frames_fft)
            self._shape = frames, channels, rate
        self._transform(0, batches * (_K_FFT // 2048))
        self._launch(self._energies, gates * pairs)
        self._transform(1, (1 << bits) // 2048)
        self._launch(self._spectra, frames_fft)
        self._launch(self._sum, 5)
        result = np.empty(count, dtype=np.float64)
        dev.download(self._out, result)
        if not np.isfinite(result).all():
            return None
        magnitude = result[:1025]
        # A tiny rounding change at the 85% crossing could move the rolloff
        # by a full bin. Recompute borderline cases on the CPU.
        power = np.cumsum(magnitude * magnitude)
        if not power[-1] or np.min(np.abs(power - 0.85 * power[-1])) <= 1e-12 * power[-1]:
            return None
        split = 1025 + rate // 50
        return FeatureTransforms(magnitude, result[1025:split], result[split:].reshape(gates, channels))
