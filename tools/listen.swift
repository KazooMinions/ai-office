// listen: on-device speech to text for AI Office's voice mode.
//
// Uses Apple's SpeechAnalyzer + SpeechTranscriber, so the audio never leaves the Mac. Prints one
// JSON object per line on stdout:
//   {"type":"ready"}                      the mic is open
//   {"type":"level","v":0.42}             mic loudness, 0..1, about 8 times a second
//   {"type":"partial","text":"..."}       words so far (they can still change)
//   {"type":"final","text":"..."}         --once: everything you said; --continuous: one finished phrase
//   {"type":"status",...} / {"type":"needs-model"} / {"type":"error","message":"..."}
//
// Usage:
//   listen [--once | --continuous] [--locale en-US] [--silence 1.3] [--wait 8] [--max 60]
//   listen --file speech.aiff     transcribe a recording (for tests)
//   --hints FILE                 words to expect, one per line (note names, AI names). With hints it
//                                uses Apple's dictation engine, which honours them ("GRE Plan", not "grey plan")
//   listen --check                is the speech model installed? is the mic allowed?
//   listen --install              download Apple's speech model for the locale (system-managed)
// --once stops after --silence seconds of quiet once you've said something, after --wait seconds
// if you say nothing, or at --max. Write "stop" to stdin (or close it) to stop and keep the text.
//
// Build: swiftc -O -parse-as-library tools/listen.swift -o bin/listen   (voice.py does this for you)
import AVFoundation
import Foundation
import Speech

func emit(_ obj: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) {
        print(s)
        fflush(stdout)
    }
}

func fail(_ message: String, code: Int32 = 1) -> Never {
    emit(["type": "error", "message": message])
    exit(code)
}

struct Options {
    var once = true
    var file: String?
    var locale = "en-US"
    var silence = 1.3
    var wait = 8.0
    var maxSecs = 60.0
    var check = false
    var install = false
    var hints: [String] = []
}

/// State shared between the audio thread, the results task and the main loop.
final class Shared: @unchecked Sendable {
    private let lock = NSLock()
    private var _activity = Date()
    private var _heard = false
    private var _stop = false
    private var _lastLevel = Date.distantPast

    var activity: Date { lock.withLock { _activity } }
    var heard: Bool { lock.withLock { _heard } }
    var stop: Bool { lock.withLock { _stop } }
    func touch(heard: Bool = false) { lock.withLock { _activity = Date(); if heard { _heard = true } } }
    func requestStop() { lock.withLock { _stop = true } }
    func levelDue() -> Bool {
        lock.withLock {
            if Date().timeIntervalSince(_lastLevel) < 0.12 { return false }
            _lastLevel = Date()
            return true
        }
    }
}

func parse() -> Options {
    var o = Options()
    var args = CommandLine.arguments.dropFirst().makeIterator()
    while let a = args.next() {
        switch a {
        case "--once": o.once = true
        case "--continuous": o.once = false
        case "--file": o.file = args.next()
        case "--locale": o.locale = args.next() ?? o.locale
        case "--silence": o.silence = Double(args.next() ?? "") ?? o.silence
        case "--wait": o.wait = Double(args.next() ?? "") ?? o.wait
        case "--max": o.maxSecs = Double(args.next() ?? "") ?? o.maxSecs
        case "--check": o.check = true
        case "--install": o.install = true
        case "--hints":
            if let path = args.next(), let text = try? String(contentsOfFile: path, encoding: .utf8) {
                o.hints = text.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
                    .filter { !$0.isEmpty }
            }
        default: fail("unknown option \(a)", code: 2)
        }
    }
    return o
}

func micStatus() -> String {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized: return "allowed"
    case .denied: return "denied"
    case .restricted: return "restricted"
    default: return "ask"
    }
}

func modelStatus(_ s: AssetInventory.Status) -> String {
    switch s {
    case .installed: return "installed"
    case .downloading: return "downloading"
    case .supported: return "not-installed"
    default: return "unsupported"
    }
}

protocol HasText { var text: AttributedString { get } }
extension SpeechTranscriber.Result: HasText {}
extension DictationTranscriber.Result: HasText {}

/// The speech module and its results as (text, isFinal).
struct Engine {
    let module: any SpeechModule
    let results: AsyncThrowingStream<(String, Bool), Error>
}

func relay<S: AsyncSequence & Sendable>(_ seq: S) -> AsyncThrowingStream<(String, Bool), Error>
    where S.Element: SpeechModuleResult & HasText {
    AsyncThrowingStream { cont in
        Task {
            do {
                for try await r in seq { cont.yield((String(r.text.characters), r.isFinal)) }
                cont.finish()
            } catch {
                cont.finish(throwing: error)
            }
        }
    }
}

func makeEngine(_ locale: Locale, _ o: Options) -> Engine {
    if o.hints.isEmpty {
        let t = SpeechTranscriber(locale: locale, transcriptionOptions: [], reportingOptions: [.volatileResults],
                                  attributeOptions: [])
        return Engine(module: t, results: relay(t.results))
    }
    let d = DictationTranscriber(locale: locale, contentHints: [.shortForm], transcriptionOptions: [.punctuation],
                                 reportingOptions: o.once ? [.volatileResults] : [.volatileResults, .frequentFinalization],
                                 attributeOptions: [])
    return Engine(module: d, results: relay(d.results))
}

@main
struct Listen {
    static func main() async {
        let o = parse()
        guard SpeechTranscriber.isAvailable else { fail("on-device speech recognition isn't available on this Mac") }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: o.locale)) else {
            fail("no speech model for \(o.locale)")
        }
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                                            reportingOptions: [.volatileResults], attributeOptions: [])
        let status = await AssetInventory.status(forModules: [transcriber])
        if o.check {
            emit(["type": "status", "locale": locale.identifier, "model": modelStatus(status), "mic": micStatus()])
            exit(0)
        }
        if status != .installed {
            guard o.install else {
                emit(["type": "needs-model", "locale": locale.identifier, "model": modelStatus(status)])
                exit(3)
            }
            do {
                let dictation = DictationTranscriber(locale: locale, preset: .shortDictation)
                if let request = try await AssetInventory.assetInstallationRequest(supporting: [transcriber, dictation]) {
                    emit(["type": "status", "model": "downloading"])
                    try await request.downloadAndInstall()
                }
                emit(["type": "status", "model": "installed"])
                exit(0)
            } catch {
                fail("couldn't install the speech model: \(error.localizedDescription)")
            }
        }
        if o.install {
            emit(["type": "status", "model": "installed"])
            exit(0)
        }
        do {
            let engine = makeEngine(locale, o)
            if let path = o.file {
                try await fromFile(path, engine, o)
            } else {
                try await fromMic(engine, o)
            }
        } catch {
            fail(error.localizedDescription)
        }
        exit(0)
    }

    /// Words to expect (vault note names, the AIs' names) so they're spelled right.
    static func applyHints(_ analyzer: SpeechAnalyzer, _ o: Options) async throws {
        guard !o.hints.isEmpty else { return }
        let context = AnalysisContext()
        context.contextualStrings[.general] = Array(o.hints.prefix(300))
        try await analyzer.setContext(context)
    }

    /// Reads results as they come. --once: returns the whole text. --continuous: prints each phrase.
    static func collect(_ results: AsyncThrowingStream<(String, Bool), Error>, _ o: Options,
                        _ shared: Shared) -> Task<String, Error> {
        Task {
            var done = ""
            var lastPartial = ""
            var pending = ""                     // words heard but not finalized yet
            for try await (t, isFinal) in results {
                pending = isFinal ? "" : t
                if isFinal {
                    if o.once {
                        done += t
                        let now = done.trimmingCharacters(in: .whitespaces)
                        if now != lastPartial { emit(["type": "partial", "text": now]); lastPartial = now }
                    } else if !t.trimmingCharacters(in: .whitespaces).isEmpty {
                        emit(["type": "final", "text": t.trimmingCharacters(in: .whitespaces)])
                    }
                } else {
                    let now = ((o.once ? done : "") + t).trimmingCharacters(in: .whitespaces)
                    if now != lastPartial && !now.isEmpty { emit(["type": "partial", "text": now]); lastPartial = now }
                }
                if !t.trimmingCharacters(in: .whitespaces).isEmpty { shared.touch(heard: true) }
            }
            let rest = pending.trimmingCharacters(in: .whitespaces)
            if !rest.isEmpty {                   // dictation can end with words never finalized
                if o.once { done += pending } else { emit(["type": "final", "text": rest]) }
            }
            return done.trimmingCharacters(in: .whitespaces)
        }
    }

    static func fromFile(_ path: String, _ engine: Engine, _ o: Options) async throws {
        let file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
        let analyzer = SpeechAnalyzer(modules: [engine.module])
        try await applyHints(analyzer, o)
        let results = collect(engine.results, o, Shared())
        try await analyzer.start(inputAudioFile: file, finishAfterFile: true)
        let text = try await results.value
        if o.once { emit(["type": "final", "text": text]) }
    }

    static func fromMic(_ engine: Engine, _ o: Options) async throws {
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            _ = await AVCaptureDevice.requestAccess(for: .audio)
        }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            fail("microphone access is off for your terminal (System Settings › Privacy & Security › Microphone)", code: 4)
        }
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [engine.module]) else {
            fail("no audio format for the speech model")
        }
        let shared = Shared()
        let analyzer = SpeechAnalyzer(modules: [engine.module])
        try await applyHints(analyzer, o)
        try await analyzer.prepareToAnalyze(in: format)
        let (stream, feed) = AsyncStream<AnalyzerInput>.makeStream()

        let audio = AVAudioEngine()
        let input = audio.inputNode
        let micFormat = input.outputFormat(forBus: 0)
        guard micFormat.sampleRate > 0 else { fail("no microphone found") }
        let converter = micFormat == format ? nil : AVAudioConverter(from: micFormat, to: format)
        input.installTap(onBus: 0, bufferSize: 2048, format: micFormat) { buffer, _ in
            if let ch = buffer.floatChannelData?[0], buffer.frameLength > 0 {
                var sum: Float = 0
                for i in 0..<Int(buffer.frameLength) { sum += ch[i] * ch[i] }
                let rms = sqrt(sum / Float(buffer.frameLength))
                let level = min(1.0, Double(rms) * 12)
                if level > 0.25 && shared.heard { shared.touch() }       // still talking: don't cut off
                if shared.levelDue() { emit(["type": "level", "v": (level * 100).rounded() / 100]) }
            }
            guard let converter else { feed.yield(AnalyzerInput(buffer: buffer)); return }
            let ratio = format.sampleRate / micFormat.sampleRate
            let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio + 1024)
            guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return }
            var fed = false
            var error: NSError?
            converter.convert(to: out, error: &error) { _, status in
                if fed { status.pointee = .noDataNow; return nil }
                fed = true
                status.pointee = .haveData
                return buffer
            }
            if error == nil && out.frameLength > 0 { feed.yield(AnalyzerInput(buffer: out)) }
        }

        // "stop" on stdin, or stdin closing, ends the listening and keeps what was heard
        Thread.detachNewThread {
            while let line = readLine() {
                if line.trimmingCharacters(in: .whitespaces) == "stop" { break }
            }
            shared.requestStop()
        }

        let results = collect(engine.results, o, shared)
        try await analyzer.start(inputSequence: stream)
        audio.prepare()
        try audio.start()
        let started = Date()
        shared.touch()
        emit(["type": "ready"])

        while !shared.stop {
            try await Task.sleep(for: .milliseconds(100))
            guard o.once else { continue }
            let quiet = Date().timeIntervalSince(shared.activity)
            let elapsed = Date().timeIntervalSince(started)
            if shared.heard && quiet > o.silence { break }
            if !shared.heard && elapsed > o.wait { break }
            if elapsed > o.maxSecs { break }
        }
        audio.stop()
        input.removeTap(onBus: 0)
        feed.finish()
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        let text = try await results.value
        if o.once { emit(["type": "final", "text": text]) }
    }
}
