// fm-ask: one prompt in (stdin), one answer out (JSON on stdout), using Apple's on-device
// Foundation Model through the FoundationModels framework. Nothing leaves the Mac.
//
//   swiftc -parse-as-library -O tools/fm_ask.swift -o bin/fm-ask
//   echo "Say pong" | bin/fm-ask --instructions "Be brief."
//
// Output: {"status":"SUCCESS","response":"..."}  or  {"status":"ERROR","error":"..."}
import Foundation
import FoundationModels

func emit(_ obj: [String: String]) {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}

@main
struct FMAsk {
    static func main() async {
        var instructions = "You are a helpful assistant. Be concise."
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--instructions"), i + 1 < args.count {
            instructions = args[i + 1]
        }
        if args.contains("--check") {
            switch SystemLanguageModel.default.availability {
            case .available: emit(["status": "SUCCESS", "response": "available"])
            case .unavailable(let reason): emit(["status": "ERROR", "error": "unavailable: \(reason)"]); exit(1)
            }
            return
        }
        let input = String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8) ?? ""
        guard case .available = SystemLanguageModel.default.availability else {
            emit(["status": "ERROR", "error": "Apple Intelligence model unavailable: \(SystemLanguageModel.default.availability)"])
            exit(1)
        }
        do {
            let session = LanguageModelSession(instructions: instructions)
            let reply = try await session.respond(to: input)
            emit(["status": "SUCCESS", "response": reply.content])
        } catch {
            emit(["status": "ERROR", "error": "\(error)"])
            exit(1)
        }
    }
}
