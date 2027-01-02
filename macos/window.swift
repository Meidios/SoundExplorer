import AppKit
import CoreGraphics

let pid = pid_t(CommandLine.arguments[1])!
for _ in 0..<180 {
    Thread.sleep(forTimeInterval: 0.25)
    let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
    guard let rows = windows as? [[String: Any]] else { continue }
    for row in rows {
        guard let owner = row[kCGWindowOwnerPID as String] as? Int32, owner == pid,
              let bounds = row[kCGWindowBounds as String] as? [String: Any],
              let width = bounds["Width"] as? Double, width >= 650,
              let height = bounds["Height"] as? Double, height >= 400,
              let app = NSRunningApplication(processIdentifier: pid) else { continue }
        print("Native window dimensions", width, height)
        Thread.sleep(forTimeInterval: 2)
        if CommandLine.arguments.last == "wait" { exit(0) }
        if app.terminate() { exit(0) }
    }
}
exit(1)
