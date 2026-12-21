import SwiftUI

// The decisions that wait on the local decision page, read by the daemon from
// `GET http://127.0.0.1:4820/api/queue`. NEEDS YOU shows one row for them: the
// count and the first title, or, when the page cannot answer, what is wrong and
// its fix. A click opens the page.
//
// No notification goes out from here: the page sends its own for each card.
//
// Card text comes from agents. The daemon cuts it to one short plain line, and
// this file shows it with `Text(verbatim:)`, never as a link or markup. The
// page address is a constant here, never a URL from the snapshot.

public struct DecisionsBlock: Codable, Equatable {
    public enum State: String, Codable {
        case ok
        case pageDown = "page_down"
        case inboxProblem = "inbox_problem"
    }

    /// The only address a click on the row opens.
    public static let pageURL = URL(string: "http://127.0.0.1:4820")!

    public let count: Int
    /// The first cards in the page's own order, at most three.
    public let oldest: [DecisionSummary]
    /// Nil for a state this build does not know, which shows no row.
    public let state: State?
    public let problemCode: String?
    public let fix: String?
    public let fixCommand: String?

    enum CodingKeys: String, CodingKey {
        case count, oldest, state, fix
        case problemCode = "problem_code"
        case fixCommand = "fix_command"
    }

    public init(count: Int, oldest: [DecisionSummary] = [], state: State?,
                problemCode: String? = nil, fix: String? = nil, fixCommand: String? = nil) {
        self.count = max(0, count)
        self.oldest = Array(oldest.prefix(3))
        self.state = state
        self.problemCode = problemCode
        self.fix = fix
        self.fixCommand = fixCommand
    }

    /// Lenient on every field, because a block this card cannot read must cost
    /// only its own row, never the whole snapshot.
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        func text(_ key: CodingKeys) -> String? {
            (try? c.decodeIfPresent(String.self, forKey: key)).flatMap { $0 }
        }
        self.init(
            count: (try? c.decodeIfPresent(Int.self, forKey: .count)).flatMap { $0 } ?? 0,
            oldest: (try? c.decodeIfPresent([DecisionSummary].self, forKey: .oldest)).flatMap { $0 } ?? [],
            state: text(.state).flatMap(State.init(rawValue:)),
            problemCode: text(.problemCode),
            fix: text(.fix),
            fixCommand: text(.fixCommand)
        )
    }

    /// The decisions that wait on you. Zero unless the page answered.
    public var waitingCount: Int { state == .ok ? count : 0 }

    /// Whether NEEDS YOU shows the row: decisions wait, or the page has a
    /// problem. An answered page with nothing waiting shows nothing.
    public var showsRow: Bool {
        switch state {
        case .ok?: count > 0
        case .pageDown?, .inboxProblem?: true
        case nil: false
        }
    }
}

public struct DecisionSummary: Codable, Equatable {
    public let title: String
    /// A short label for the kind of ask, e.g. "Pick a name". Nil when the card has none.
    public let type: String?

    public init(title: String, type: String? = nil) {
        self.title = title
        self.type = type
    }

    enum CodingKeys: String, CodingKey { case title, type }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let title = (try? c.decodeIfPresent(String.self, forKey: .title)).flatMap { $0 }
        self.init(
            title: title.flatMap { $0.isEmpty ? nil : $0 } ?? "untitled decision",
            type: (try? c.decodeIfPresent(String.self, forKey: .type)).flatMap { $0 }
        )
    }
}

extension HUDSnapshot {
    /// What the menu bar pill counts: the sessions blocked on you and the
    /// decisions that wait on the page.
    public var needsYouCount: Int {
        waitingAgentCount + (decisions?.waitingCount ?? 0)
    }
}

/// The DECISIONS group of NEEDS YOU: a heading and one row.
struct DecisionsGroup: View {
    let block: DecisionsBlock
    /// Called with the page address on a click. Nil in previews and tests.
    var onOpen: ((URL) -> Void)?

    @State private var didCopy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            heading.padding(.bottom, 4)
            row
                .padding(.vertical, 2)
                .padding(.trailing, 6)
                .clickableRow(isEnabled: isClickable)
                .onTapGesture(perform: act)
                .help(Self.help(block))
        }
    }

    private var heading: some View {
        HStack(spacing: 7) {
            Circle().fill(block.state == .ok ? Theme.red : Theme.forest).frame(width: 7, height: 7)
            Text("DECISIONS")
                .font(Theme.label(10, weight: .semibold))
                .tracking(1.0)
                .foregroundStyle(Theme.muted)
            if block.state == .ok {
                Text("\(block.count)")
                    .font(Theme.mono(10))
                    .foregroundStyle(Theme.faint)
            }
        }
    }

    @ViewBuilder
    private var row: some View {
        if block.state == .ok, let first = block.oldest.first {
            waitingRow(first)
        } else {
            problemRow
        }
    }

    private func waitingRow(_ first: DecisionSummary) -> some View {
        HStack(spacing: 9) {
            Text("page")
                .font(Theme.label(11))
                .foregroundStyle(Theme.faint)
                .frame(width: 44, alignment: .leading)
            Text(verbatim: first.title)
                .font(Theme.label(12))
                .foregroundStyle(Theme.text)
                .lineLimit(1)
                .truncationMode(.tail)
                .layoutPriority(1)
            if let type = first.type, !type.isEmpty {
                Text(verbatim: type)
                    .font(Theme.label(11))
                    .foregroundStyle(Theme.muted)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            Spacer(minLength: 8)
            if let more = Self.moreText(block) {
                Text(more)
                    .font(Theme.label(10))
                    .foregroundStyle(Theme.faint)
                    .fixedSize()
            }
        }
        .padding(.leading, 14)
    }

    private var problemRow: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 9) {
                Text("page")
                    .font(Theme.label(11))
                    .foregroundStyle(Theme.faint)
                    .frame(width: 44, alignment: .leading)
                Text(Self.problemText(block))
                    .font(Theme.label(12))
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                Spacer(minLength: 8)
                Text(Self.actionText(block, didCopy: didCopy))
                    .font(Theme.label(11))
                    .foregroundStyle(Theme.accent)
                    .fixedSize()
            }
            FixLine(fix: block.fix ?? "", command: block.fixCommand ?? "")
                .padding(.leading, 37)  // under the message, past the "page" column
        }
        .padding(.leading, 14)
    }

    /// A page-down row copies its start command. Every other row opens the page.
    private var copiesCommand: Bool {
        block.state == .pageDown && !(block.fixCommand ?? "").isEmpty
    }

    private var isClickable: Bool { copiesCommand || onOpen != nil }

    /// What a click does. Nothing from a card can change it: only the state, and the daemon's own command.
    public enum Click: Equatable {
        case copy(String)
        case open(URL)
    }

    public static func click(_ block: DecisionsBlock) -> Click {
        if block.state == .pageDown, let command = block.fixCommand, !command.isEmpty {
            return .copy(command)
        }
        return .open(DecisionsBlock.pageURL)
    }

    private func act() {
        switch Self.click(block) {
        case .copy(let command):
            AppActions.copyToClipboard(command)
            didCopy = true
        case .open(let url):
            onOpen?(url)
        }
    }

    static func moreText(_ block: DecisionsBlock) -> String? {
        block.count > 1 ? "+\(block.count - 1) more" : nil
    }

    static func problemText(_ block: DecisionsBlock) -> String {
        switch (block.state, block.problemCode) {
        case (.pageDown?, "not_answering"?): "The decision page does not answer."
        case (.pageDown?, _): "The decision page is not running."
        case (_, "bad_answer"?): "The decision page gave an answer the card cannot read."
        case (_, let code?): "The Inbox cannot give the decisions (\(code))."
        default: "The Inbox cannot give the decisions."
        }
    }

    static func actionText(_ block: DecisionsBlock, didCopy: Bool) -> String {
        guard block.state == .pageDown, !(block.fixCommand ?? "").isEmpty else { return "open page ↗" }
        return didCopy ? "copied" : "copy command"
    }

    static func help(_ block: DecisionsBlock) -> String {
        if block.state == .pageDown, !(block.fixCommand ?? "").isEmpty {
            return "Copy the command that starts the decision page"
        }
        return "Open the decision page"
    }
}
