// Read-only macOS Accessibility lookup. DeskDive remains the sole input owner.
import ApplicationServices
import Foundation

struct Query: Decodable {
    let id: String
    let name: String
}

struct Candidate: Codable {
    let role: String
    let enabled: Bool
    let rect: [Double]
}

struct ResultBox: Encodable {
    let status: String
    var box: [Double]? = nil
    var role: String? = nil
}

func select(_ candidates: [Candidate], window: CGRect) -> ResultBox {
    guard !candidates.isEmpty else { return ResultBox(status: "missing") }
    guard candidates.count == 1 else { return ResultBox(status: "ambiguous") }
    let item = candidates[0]
    guard item.enabled, item.rect.count == 4 else { return ResultBox(status: "blocked") }
    let r = CGRect(x: item.rect[0], y: item.rect[1], width: item.rect[2], height: item.rect[3])
    guard item.rect[2] > 0, item.rect[3] > 0, window.contains(r) else {
        return ResultBox(status: "blocked")
    }
    return ResultBox(status: "found", box: [
        (r.minX - window.minX) / window.width, (r.minY - window.minY) / window.height,
        r.width / window.width, r.height / window.height
    ], role: item.role)
}

func attribute(_ node: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(node, name as CFString, &value) == .success else { return nil }
    return value
}

func frame(_ node: AXUIElement) -> CGRect? {
    guard let p = attribute(node, kAXPositionAttribute), CFGetTypeID(p) == AXValueGetTypeID(),
          let s = attribute(node, kAXSizeAttribute), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
    var origin = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &origin),
          AXValueGetValue(s as! AXValue, .cgSize, &size) else { return nil }
    return CGRect(origin: origin, size: size)
}

func key(_ s: String) -> String {
    s.precomposedStringWithCanonicalMapping.lowercased().split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
}

func lookup(_ query: Query) -> ResultBox {
    guard AXIsProcessTrusted() else { return ResultBox(status: "permission") }
    let system = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(system, 0.25)
    guard let app = attribute(system, kAXFocusedApplicationAttribute),
          CFGetTypeID(app) == AXUIElementGetTypeID() else { return ResultBox(status: "focus") }
    let focused = app as! AXUIElement
    var pid: pid_t = 0
    guard AXUIElementGetPid(focused, &pid) == .success,
          let id = CGWindowID(query.id),
          let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                     kCGNullWindowID) as? [[String: Any]],
          let entry = windows.first(where: { ($0[kCGWindowOwnerPID as String] as? Int32) == pid &&
              ($0[kCGWindowLayer as String] as? Int) == 0 }),
          (entry[kCGWindowNumber as String] as? UInt32) == id,
          let raw = entry[kCGWindowBounds as String] as? NSDictionary,
          let expected = CGRect(dictionaryRepresentation: raw),
          let value = attribute(focused, kAXFocusedWindowAttribute),
          CFGetTypeID(value) == AXUIElementGetTypeID() else { return ResultBox(status: "focus") }
    let window = value as! AXUIElement
    guard let bounds = frame(window), expected.insetBy(dx: -1, dy: -1).contains(bounds),
          bounds.insetBy(dx: -1, dy: -1).contains(expected) else { return ResultBox(status: "focus") }
    let wanted = key(query.name)
    let roles = ["AXButton", "AXCheckBox", "AXRadioButton", "AXLink", "AXPopUpButton"]
    var stack = [window]
    var found = [Candidate]()
    var visited = 0
    var target: AXUIElement?
    while let element = stack.popLast() {
        visited += 1
        guard visited <= 1500 else { return ResultBox(status: "limit") }
        let role = attribute(element, kAXRoleAttribute) as? String ?? ""
        if roles.contains(role) {
            let names = [kAXTitleAttribute, kAXDescriptionAttribute].compactMap { attribute(element, $0) as? String }
            if names.contains(where: { key($0) == wanted }) {
                let box: [Double] = frame(element).map { [$0.minX, $0.minY, $0.width, $0.height] } ?? []
                found.append(Candidate(role: role, enabled: attribute(element, kAXEnabledAttribute) as? Bool == true, rect: box))
                target = element
                if found.count > 1 { return ResultBox(status: "ambiguous") }
            }
        }
        if let children = attribute(element, kAXChildrenAttribute) as? [AXUIElement] {
            guard children.count + stack.count + visited <= 1500 else { return ResultBox(status: "limit") }
            stack.append(contentsOf: children)
        }
    }
    let result = select(found, window: expected)
    guard let target, let box = result.box else { return result }
    let x = expected.minX + (box[0]+box[2]/2)*expected.width
    let y = expected.minY + (box[1]+box[3]/2)*expected.height
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(system, Float(x), Float(y), &hit) == .success else {
        return ResultBox(status: "blocked")
    }
    // A button may contain a static label. Accept only that control or its descendants.
    for _ in 0..<6 {
        guard let node = hit else { break }
        if CFEqual(node, target) { return result }
        guard let parent = attribute(node, kAXParentAttribute),
              CFGetTypeID(parent) == AXUIElementGetTypeID() else { break }
        hit = (parent as! AXUIElement)
    }
    return ResultBox(status: "blocked")
}

if CommandLine.arguments.dropFirst().first == "--self-test" {
    let rect = CGRect(x: -500, y: 0, width: 400, height: 200)
    let item = Candidate(role: "AXButton", enabled: true, rect: [-400, 50, 100, 50])
    precondition(select([item], window: rect).box == [0.25, 0.25, 0.25, 0.25])
    precondition(select([item, item], window: rect).status == "ambiguous")
    precondition(select([], window: rect).status == "missing")
    precondition(select([item], window: .zero).status == "blocked")
    precondition(select([Candidate(role: "AXButton", enabled: false, rect: item.rect)], window: rect).status == "blocked")
    print("Accessibility geometry and selection OK")
} else if CommandLine.arguments.dropFirst().first == "--check" {
    print(AXIsProcessTrusted() ? "Accessibility available" : "Accessibility permission missing")
    exit(AXIsProcessTrusted() ? 0 : 1)
} else {
    let query = try JSONDecoder().decode(Query.self, from: FileHandle.standardInput.readDataToEndOfFile())
    FileHandle.standardOutput.write(try JSONEncoder().encode(lookup(query)))
}
