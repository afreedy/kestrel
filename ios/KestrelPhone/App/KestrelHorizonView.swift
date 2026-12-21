#if os(iOS)
import KestrelPhoneCore
import MetalKit
import SwiftUI

enum KestrelHorizonMood: Float, Sendable, Equatable {
    case idle = 0
    case listening = 1
    case running = 2
    case approval = 3
    case done = 4
    case error = 5

    var windStrength: Double {
        switch self {
        case .idle: return 0.95
        case .listening: return 1.55
        case .running: return 1.85
        case .approval: return 0.25
        case .done: return 0.80
        case .error: return 0.45
        }
    }

    var horizonFraction: CGFloat {
        switch self {
        case .approval: return 0.78
        case .listening: return 0.66
        case .running: return 0.65
        default: return 0.67
        }
    }
}

private struct SkyUniforms {
    var size: SIMD2<Float>
    var time: Float
    var mood: Float
    var audioLevel: Float
    var horizon: Float
    var wind: Float
    var count: Float
}

private let kestrelSkyMetalSource = """
#include <metal_stdlib>
using namespace metal;

struct SkyUniforms {
    float2 size;
    float time;
    float mood;
    float audioLevel;
    float horizon;
    float wind;
    float count;
};

struct VertexOut {
    float4 position [[position]];
};

vertex VertexOut kestrelSkyVertex(uint vid [[vertex_id]]) {
    float2 p = float2((vid << 1) & 2, vid & 2);
    VertexOut out;
    out.position = float4(p * 2.0f - 1.0f, 0.0f, 1.0f);
    return out;
}

// Low sun meadow from site/app/grass.ts. One 16-vertex strip per blade.
constant float height = 1.05f, wind = 1.26f, angle = -0.925f, light = 1.26f, warm = .72f;

struct Blade { float4 position [[position]]; float3 col; };

static inline float r(float x){uint n=uint(x);n=(n^(n>>16u))*0x7feb352du;n=(n^(n>>15u))*0x846ca68bu;return float(n^(n>>16u))/4294967296.f;}
vertex Blade meadowVertex(uint gl_InstanceID [[instance_id]], uint gl_VertexID [[vertex_id]],
                          constant SkyUniforms &u [[buffer(0)]]) {
  float count = u.count;
  float time = u.time * (6.2831853f / 7.4f);
  float aspect = min(1.25f, 2.0f * u.size.y * u.horizon / u.size.x);
  Blade out;

  float i=float(gl_InstanceID),d=i/count,x=r(i*7.f+1.f)*1420.f-100.f;
  float t=float(gl_VertexID/2)/7.f,side=float(gl_VertexID%2)*2.f-1.f;
  float edge=smoothstep(55.f,470.f,abs(x-600.f));
  float y=198.f+min(1.f,x/400.f)*33.f+15.f*smoothstep(600.f,1080.f,x)-15.f*smoothstep(1070.f,1191.f,x);
  float patchy=sin(x*.032f+d*6.f)*.42f+sin(x*.085f+d*14.f)*.2f+sin(x*.014f-d*5.f)*.38f;
  // Spread the nearest rows into the green without moving the crest.
  float depth = 420.f * d + 200.f * smoothstep(.56f, 1.f, d);
  float root = y - 12.f - depth + r(i*7.f+2.f) * 16.f;
  float gust=sin(x*.014f-3.0f*time+4.f*d)+.38f*sin(x*.036f-4.0f*time+7.f*d);
  float h=(56.f+70.f*d+edge*49.f-32.f*exp(-pow(abs(x-800.f)/150.f,2.f)))*(.56f+.66f*r(i*7.f+3.f))*(1.f+patchy*.29f);
  float f=r(i*7.f+4.f);
  h*=height;
  float lean=wind*u.wind*(.29f+.23f*gust)+.23f*patchy+.86f*(f-.5f);
  float seed=step(.989f,r(i*7.f+5.f));
  h*=1.f+.26f*seed;
  float w=(.44f+r(i*7.f+6.f)*1.52f)*(1.f+d)*pow(1.f-t,.68f);
  w=mix(w,.55f+1.65f*smoothstep(.68f,.85f,t)*(1.f-smoothstep(.9f,1.f,t)),seed);
  float X=x+aspect*h*(lean*t*t+.26f*(f-.5f)*t)+w*side*sqrt(34000.f/count);
  float Y=root+h*(t-.36f*abs(lean)*t*t*t);
  // Leave the last word of the headline clear even as the gusts travel.
  float clearing = 1.f - smoothstep(110.f, 260.f, abs(X - 841.f));
  Y -= clearing * max(0.f, Y - 273.f) * .90f;
  out.position=float4(X/595.5f-1.f, 2.f*u.horizon*(1.f+(Y-225.f)/600.f)-1.f,0.f,1.f);
  float sun=clamp(.36f+.37f*patchy+.24f*gust+.41f*r(i*7.f+5.f),0.f,1.f);
  float3 base=float3(.088f,.127f,.057f),tip=mix(float3(.30f,.355f,.125f),float3(.78f,.70f,.33f),sun);
  tip=mix(tip,float3(.92f,.78f,.45f),seed*smoothstep(.6f,.82f,t));

  float facing=cos(angle-atan(lean*2.f+(f-.5f)));
  float beam=1.f+.48f*sin(angle)*(2.f*x/1191.f-1.f)+.34f*(facing-.5f)*abs(sin(angle));
  tip=mix(tip,float3(1.f,.68f,.25f),.48f*max(0.f,warm));
  tip=mix(tip,float3(.18f,.52f,.35f),.74f*max(0.f,-warm));
  base*=float3(1.f+.34f*warm,1.f,1.f-.45f*warm);
  out.col=beam*light*mix(base,tip,t*t*.77f+.18f)*(.63f+.47f*r(i*7.f+2.f))*(1.f+.12f*side)*(.62f+.38f*smoothstep(5.f,255.f,Y))*(.60f+.40f*smoothstep(90.f,300.f,abs(X-595.f)+max(0.f,Y-164.f)*2.f));

  return out;
}

fragment float4 meadowFragment(Blade blade [[stage_in]], constant SkyUniforms &u [[buffer(0)]]) {
  float x = blade.position.x / (u.size.y * u.horizon);
  float y = (1.f - blade.position.y / u.size.y) / u.horizon;
  float fade = .50f + .045f * sin(8.f * x) + .025f * sin(19.f * x);
  return float4(mix(float3(.075f,.098f,.042f), blade.col, smoothstep(.08f,fade+.2f,y)),1.f);
}

static inline float hash13(float3 p) {
    p = fract(p * 0.1031f);
    p += dot(p, p.zyx + 31.32f);
    return fract((p.x + p.y) * p.z);
}

static inline float vnoise3(float3 x) {
    float3 i = floor(x);
    float3 f = fract(x);
    f = f * f * (3.0f - 2.0f * f);
    float n000 = hash13(i + float3(0, 0, 0));
    float n100 = hash13(i + float3(1, 0, 0));
    float n010 = hash13(i + float3(0, 1, 0));
    float n110 = hash13(i + float3(1, 1, 0));
    float n001 = hash13(i + float3(0, 0, 1));
    float n101 = hash13(i + float3(1, 0, 1));
    float n011 = hash13(i + float3(0, 1, 1));
    float n111 = hash13(i + float3(1, 1, 1));
    return mix(
        mix(mix(n000, n100, f.x), mix(n010, n110, f.x), f.y),
        mix(mix(n001, n101, f.x), mix(n011, n111, f.x), f.y),
        f.z
    );
}

static inline float3 rotM3(float3 p) {
    return float3(
         0.00f * p.x - 0.80f * p.y - 0.60f * p.z,
         0.80f * p.x + 0.36f * p.y - 0.48f * p.z,
         0.60f * p.x - 0.48f * p.y + 0.64f * p.z
    );
}

static inline float cumulusNoise(float3 p) {
    float f = 0.0f;
    float a = 0.56f;
    for (int i = 0; i < 3; i++) {
        float n = vnoise3(p);
        float billow = 1.0f - abs(n * 2.0f - 1.0f);
        f += a * (i < 2 ? mix(n, billow * billow, 0.62f) : n);
        p = rotM3(p) * 2.12f + float3(1.9f, 3.3f, 2.1f);
        a *= 0.48f;
    }
    return f;
}

static inline float cumulusShadow(float3 p) {
    float n0 = vnoise3(p);
    float b0 = 1.0f - abs(n0 * 2.0f - 1.0f);
    float n1 = vnoise3(rotM3(p) * 2.12f + float3(1.9f, 3.3f, 2.1f));
    return mix(n0, b0 * b0, 0.56f) * 0.66f + n1 * 0.34f;
}

static inline float textClearing(float2 uv) {
    float2 p = (uv - float2(0.46f, 0.68f)) / float2(0.42f, 0.24f);
    float m = smoothstep(0.55f, 1.25f, length(p));
    return mix(1.0f, m, 0.86f);
}

static inline float cloudEnvelope(float2 uv, float hNorm) {
    float ridgeH = 0.38f + 0.055f * sin(uv.x * 6.4f - 0.4f) + 0.032f * sin(uv.x * 12.8f + 1.1f);
    float lowRidge = smoothstep(ridgeH + 0.13f, ridgeH - 0.14f, uv.y) * 1.12f;

    float2 pL = (uv - float2(-0.04f, 0.46f)) / float2(0.26f, 0.22f);
    float leftCol = smoothstep(1.08f, 0.08f, length(pL)) * 1.06f;

    float2 pR = (uv - float2(0.98f, 0.80f)) / float2(0.24f, 0.15f);
    float topRight = smoothstep(1.08f, 0.10f, length(pR)) * 0.96f;

    float env = max(max(leftCol, topRight), lowRidge);
    return env * smoothstep(0.0f, 0.15f, hNorm) * smoothstep(1.0f, 0.18f, hNorm);
}

static inline float evalDensity(float3 pos, float2 uv, float hNorm, float clearMask, float3 wind, bool cheap, float cover) {
    float3 warpPos = pos * 1.50f + wind;
    float2 warp = float2(
        vnoise3(warpPos) - 0.5f,
        vnoise3(warpPos + float3(5.2f, 1.7f, 3.4f)) - 0.5f
    ) * 0.14f;

    float env = cloudEnvelope(uv + warp, hNorm);
    if (env <= 0.01f) return 0.0f;

    float3 q = pos * 1.95f + wind;
    float base = cheap ? cumulusShadow(q) : cumulusNoise(q);
    float fine = cheap ? 0.5f : vnoise3(q * 3.1f - wind * 1.4f + float3(4.1f, 2.3f, 1.7f));

    float d = base * env * cover - 0.30f;
    float edgeFactor = 1.0f - clamp(d * 2.1f, 0.0f, 1.0f);
    d -= (1.0f - fine) * 0.26f * edgeFactor;
    d *= clearMask;
    return clamp(d * 5.2f, 0.0f, 1.0f);
}

fragment float4 kestrelSkyFragment(VertexOut in [[stage_in]], constant SkyUniforms &u [[buffer(0)]]) {
    float2 safeSize = max(u.size, float2(1.0f, 1.0f));
    float2 position = in.position.xy;
    float2 uv = float2(position.x / safeSize.x, 1.0f - position.y / safeSize.y);
    if (uv.y < u.horizon * 0.94f) return float4(0.075f,0.098f,0.042f,1.f);
    float2 ndc = float2(
        (position.x * 2.0f - safeSize.x) / min(safeSize.x, safeSize.y),
        ((safeSize.y - position.y) * 2.0f - safeSize.y) / min(safeSize.x, safeSize.y)
    );
    float3 rd = normalize(float3(ndc.x * 0.72f, ndc.y * 0.72f + 0.12f, 1.25f));
    float3 sunDir = normalize(float3(-0.32f, 0.80f, 0.50f));

    float h = clamp(uv.y, 0.0f, 1.0f);
    float3 zenith  = float3(0.024f, 0.306f, 0.847f);
    float3 midSky  = float3(0.082f, 0.510f, 0.941f);
    float3 horizon = float3(0.510f, 0.827f, 0.980f);

    if (u.mood > 0.5f && u.mood < 1.5f) {
        zenith  = float3(0.016f, 0.220f, 0.660f);
        midSky  = float3(0.047f, 0.373f, 0.816f);
        horizon = float3(0.450f, 0.760f, 0.945f);
    } else if (u.mood >= 1.5f && u.mood < 2.5f) {
        zenith  = float3(0.039f, 0.298f, 0.788f);
        midSky  = float3(0.118f, 0.490f, 0.886f);
        horizon = float3(0.760f, 0.886f, 0.925f);
    } else if (u.mood >= 2.5f && u.mood < 3.5f) {
        zenith  = float3(0.086f, 0.239f, 0.361f);
        midSky  = float3(0.118f, 0.322f, 0.475f);
        horizon = float3(0.192f, 0.478f, 0.620f);
    } else if (u.mood >= 4.5f) {
        zenith  = float3(0.145f, 0.353f, 0.510f);
        midSky  = float3(0.294f, 0.494f, 0.580f);
        horizon = float3(0.494f, 0.627f, 0.592f);
    }

    float3 skyCol = mix(horizon, midSky, smoothstep(0.08f, 0.54f, h));
    skyCol = mix(skyCol, zenith, smoothstep(0.46f, 0.98f, h));
    float sunAmt = max(dot(rd, sunDir), 0.0f);
    skyCol += float3(0.95f, 0.98f, 1.0f) * pow(sunAmt, 7.0f) * 0.12f;
    skyCol = clamp(skyCol, 0.0f, 1.0f);

    if (uv.y > 0.64f && uv.x > 0.22f && uv.x < 0.74f) {
        return float4(skyCol, 1.0f);
    }

    float driftRate = (u.mood >= 1.5f && u.mood < 2.5f) ? 2.15f : ((u.mood >= 2.5f && u.mood < 3.5f) ? 0.35f : 1.05f + u.audioLevel * 0.65f);
    float cover = (u.mood >= 2.5f && u.mood < 3.5f) ? 0.92f : ((u.mood >= 4.5f) ? 0.85f : 1.24f);
    float clearMask = textClearing(uv);
    float3 wind = float3(-u.time * driftRate * 0.09f, 0.0f, u.time * driftRate * 0.02f);

    float dither = fract(52.9829189f * fract(dot(position, float2(0.06711056f, 0.00583715f))));
    const int STEPS = 16;
    float tMin = 1.5f;
    float tMax = 5.1f;
    float dt = (tMax - tMin) / float(STEPS);
    float t = tMin + dither * dt * 0.65f;

    float transmittance = 1.0f;
    float3 accum = float3(0.0f);
    float cosTheta = dot(rd, sunDir);
    float phase = mix(0.88f, 1.22f, pow(clamp(cosTheta * 0.5f + 0.5f, 0.0f, 1.0f), 3.0f));

    for (int i = 0; i < STEPS; i++) {
        if (transmittance < 0.03f) break;
        float hNorm = clamp((t - tMin) / (tMax - tMin), 0.0f, 1.0f);
        float3 pos = float3(
            ndc.x * (1.30f + hNorm * 0.42f),
            ndc.y * (1.30f + hNorm * 0.38f) + hNorm * 0.82f,
            t * 0.88f
        );
        float d = evalDensity(pos, uv, hNorm, clearMask, wind, false, cover);
        if (d > 0.01f) {
            float dSun = evalDensity(
                pos + sunDir * 0.40f,
                uv + float2(-0.020f, 0.042f),
                clamp(hNorm + 0.11f, 0.0f, 1.0f),
                clearMask,
                wind,
                true,
                cover
            );
            float opticalDepth = dSun * 1.18f;
            float beer = exp(-opticalDepth * 2.20f);
            float multiScatter = 0.28f + 0.72f * exp(-opticalDepth * 0.62f);
            float heightLight = mix(0.44f, 1.06f, smoothstep(0.04f, 0.74f, hNorm));
            float direct = clamp((beer * 0.78f + multiScatter * 0.34f) * heightLight * phase, 0.0f, 1.0f);

            bool duskOrHaze = (u.mood >= 2.5f && u.mood < 3.5f) || (u.mood >= 4.5f);
            float3 shadowCol = duskOrHaze
                ? float3(0.28f, 0.44f, 0.58f)
                : mix(float3(0.37f, 0.60f, 0.84f), float3(0.62f, 0.79f, 0.95f), uv.y * 0.5f + 0.18f);
            float3 sunlitCol = duskOrHaze
                ? float3(0.84f, 0.89f, 0.93f)
                : ((u.mood >= 1.5f && u.mood < 2.5f) ? float3(1.0f, 0.985f, 0.945f) : float3(1.0f, 0.996f, 0.988f));
            float3 sampleCol = mix(shadowCol, sunlitCol, smoothstep(0.08f, 0.84f, direct));

            float alpha = 1.0f - exp(-d * dt * 3.10f);
            accum += sampleCol * alpha * transmittance;
            transmittance *= (1.0f - alpha);
        }
        t += dt;
    }

    float3 finalCol = clamp(accum + skyCol * transmittance, 0.0f, 1.0f);
    return float4(finalCol, 1.0f);
}
"""

/// Runtime-compiled Metal volumetric cumulus sky (requires zero offline MetalToolchain on macOS).
private struct KestrelMetalSkyView: UIViewRepresentable {
    let mood: KestrelHorizonMood
    let audioLevel: CGFloat
    let paused: Bool

    final class Coordinator: NSObject, MTKViewDelegate {
        var device: MTLDevice?
        var commandQueue: MTLCommandQueue?
        var meadow: MTLRenderPipelineState?
        var pipeline: MTLRenderPipelineState?
        var startDate = Date()
        var mood = KestrelHorizonMood.idle
        var audioLevel: Float = 0

        func setup(view: MTKView) {
            guard let dev = MTLCreateSystemDefaultDevice() else { return }
            self.device = dev
            self.commandQueue = dev.makeCommandQueue()
            view.device = dev
            view.colorPixelFormat = .bgra8Unorm
            view.framebufferOnly = true
            view.preferredFramesPerSecond = 30
            view.contentScaleFactor = min(UIScreen.main.scale, 1.5)
            view.isOpaque = false
            view.backgroundColor = .clear

            do {
                let lib = try dev.makeLibrary(source: kestrelSkyMetalSource, options: nil)
                guard let vfn = lib.makeFunction(name: "kestrelSkyVertex"),
                      let ffn = lib.makeFunction(name: "kestrelSkyFragment")
                else { return }
                let desc = MTLRenderPipelineDescriptor()
                desc.vertexFunction = vfn
                desc.fragmentFunction = ffn
                desc.colorAttachments[0].pixelFormat = view.colorPixelFormat
                self.pipeline = try dev.makeRenderPipelineState(descriptor: desc)
                desc.vertexFunction = lib.makeFunction(name: "meadowVertex")
                desc.fragmentFunction = lib.makeFunction(name: "meadowFragment")
                meadow = try dev.makeRenderPipelineState(descriptor: desc)
            } catch {
                self.pipeline = nil
            }
        }

        func mtkView(_ view: MTKView, drawableSizeWillChange size: CGSize) {}

        func draw(in view: MTKView) {
            guard let pipeline, let meadow,
                  let queue = commandQueue,
                  let drawable = view.currentDrawable,
                  let rpd = view.currentRenderPassDescriptor,
                  let cmd = queue.makeCommandBuffer(),
                  let enc = cmd.makeRenderCommandEncoder(descriptor: rpd)
            else { return }

            let size = view.drawableSize
            var uniforms = SkyUniforms(
                size: SIMD2<Float>(Float(size.width), Float(size.height)),
                time: view.isPaused ? 1.5 : Float(Date().timeIntervalSince(startDate)),
                mood: mood.rawValue,
                audioLevel: audioLevel,
                horizon: Float(1 - mood.horizonFraction),
                wind: Float(mood.windStrength) + audioLevel * 1.5,
                count: min(28000, 8500 + Float(view.bounds.width) * 12).rounded()
            )
            enc.setRenderPipelineState(pipeline)
            enc.setFragmentBytes(&uniforms, length: MemoryLayout<SkyUniforms>.stride, index: 0)
            enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 3)
            enc.setRenderPipelineState(meadow)
            enc.setVertexBytes(&uniforms, length: MemoryLayout<SkyUniforms>.stride, index: 0)
            enc.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 16, instanceCount: Int(uniforms.count))
            enc.endEncoding()
            cmd.present(drawable)
            cmd.commit()
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> MTKView {
        let view = MTKView()
        context.coordinator.mood = mood
        context.coordinator.audioLevel = Float(audioLevel)
        context.coordinator.setup(view: view)
        view.delegate = context.coordinator
        view.isPaused = paused
        view.enableSetNeedsDisplay = paused
        if paused { view.setNeedsDisplay() }
        return view
    }

    func updateUIView(_ uiView: MTKView, context: Context) {
        context.coordinator.mood = mood
        context.coordinator.audioLevel = Float(audioLevel)
        uiView.isPaused = paused
        uiView.enableSetNeedsDisplay = paused
        if paused { uiView.setNeedsDisplay() }
    }
}

struct KestrelHorizonView: View {
    let mood: KestrelHorizonMood
    let audioLevel: CGFloat

    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        ZStack {
            LinearGradient(colors: fallbackSkyColors, startPoint: .top, endPoint: .bottom)
            KestrelMetalSkyView(mood: mood, audioLevel: audioLevel, paused: reduceMotion)
        }
        .ignoresSafeArea()
    }

    private var fallbackSkyColors: [Color] {
        switch mood {
        case .approval:
            return [Color(red: 0.086, green: 0.239, blue: 0.361), Color(red: 0.192, green: 0.478, blue: 0.620)]
        case .error:
            return [Color(red: 0.145, green: 0.353, blue: 0.510), Color(red: 0.494, green: 0.627, blue: 0.592)]
        default:
            return [
                Color(red: 0.024, green: 0.306, blue: 0.847),
                Color(red: 0.082, green: 0.510, blue: 0.941),
                Color(red: 0.510, green: 0.827, blue: 0.980),
            ]
        }
    }
}
#endif
