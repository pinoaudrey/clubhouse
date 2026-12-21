import Foundation

// A hand-built snapshot used by the preview render and SwiftUI previews. It is
// deliberately shaped to exercise every visual state in the spec: a pressured
// sub with a pace line, a healthy sub, a spent Fable limit, waiting agents, and
// a full value block. The `now` is pinned so countdowns render deterministically.
extension HUDSnapshot {
    public static let previewNow: Date = {
        var c = DateComponents()
        c.year = 2026; c.month = 7; c.day = 21
        c.hour = 9; c.minute = 41; c.second = 0
        c.timeZone = TimeZone(identifier: "America/New_York")
        return Calendar(identifier: .gregorian).date(from: c)!
    }()

    private static func at(_ minutesFromNow: Int) -> Date {
        previewNow.addingTimeInterval(TimeInterval(minutesFromNow * 60))
    }

    public static let sample: HUDSnapshot = {
        let team = Subscription(
            id: "claude-team",
            provider: "claude",
            label: "Claude Team",
            trees: ["cswap:team"],
            readAt: at(-2),
            windows: [
                Window(kind: "session_5h", pctLeft: 18, resetsAt: at(126),
                       pace: Pace(projectedDryAt: at(41), marginSeconds: 85 * 60)),
                Window(kind: "weekly_7d", pctLeft: 61, resetsAt: at(4 * 24 * 60 + 3 * 60), pace: nil),
            ],
            tightest: Window(kind: "session_5h", pctLeft: 18, resetsAt: at(126), pace: nil),
            stale: nil,
            activeAgents: 2
        )
        let personal = Subscription(
            id: "claude-max",
            provider: "claude",
            label: "Claude Max",
            // The default tree plus this account's own cswap profile: one
            // organization reached two ways, and the one currently signed in.
            trees: ["~/.claude", "cswap:personal"],
            active: true,
            readAt: at(-2),
            windows: [
                Window(kind: "session_5h", pctLeft: 74, resetsAt: at(72), pace: nil),
                Window(kind: "weekly_7d", pctLeft: 88, resetsAt: at(5 * 24 * 60), pace: nil),
                Window(kind: "weekly_fable", pctLeft: 0, resetsAt: at(2 * 24 * 60 + 6 * 60), pace: nil),
            ],
            tightest: Window(kind: "weekly_fable", pctLeft: 0, resetsAt: at(2 * 24 * 60 + 6 * 60), pace: nil),
            stale: nil,
            activeAgents: 0
        )
        let codex = Subscription(
            id: "codex",
            provider: "codex",
            label: "Codex Pro",
            active: true,
            // Deliberately old: Codex only updates when you use Codex, so this
            // is its normal state after a quiet day and the pod must say so.
            readAt: at(-3 * 24 * 60),
            windows: [
                Window(kind: "session_5h", pctLeft: 52, resetsAt: at(38), pace: nil),
                Window(kind: "weekly", pctLeft: 43, resetsAt: at(3 * 24 * 60 + 8 * 60), pace: nil),
            ],
            tightest: Window(kind: "session_5h", pctLeft: 52, resetsAt: at(38), pace: nil),
            stale: nil,
            activeAgents: 1
        )

        // Two sessions blocked on you (one in a Terminal tab, one in the Desktop
        // app), two finished within the last two hours, and one that finished
        // long enough ago that NEEDS YOU leaves it out.
        let agents = [
            Agent(pid: 4821, tool: "claude", project: "prototype-ehr",
                  cwd: "/Users/j/prototype-ehr", state: "waiting",
                  action: "permission to run tests", sinceSeconds: 40 * 60,
                  subscriptionID: "claude-team", sessionID: "4b5d8bef",
                  title: "Fix the intake form validation", surface: "terminal",
                  tty: "ttys004", stateSince: at(-14)),
            Agent(pid: 6120, tool: "claude", project: "web-app",
                  cwd: "/Users/j/web-app", state: "waiting",
                  action: "input needed", sinceSeconds: 95 * 60,
                  subscriptionID: "claude-max", sessionID: "8d466826",
                  title: "Hold intake sections until check-in", surface: "desktop",
                  hostSessionID: "local_24dad477-a055-41a0-83fb-295c5b937828",
                  stateSince: at(-3)),
            Agent(pid: 4822, tool: "claude", project: "web-app",
                  cwd: "/Users/j/web-app", state: "working",
                  action: nil, sinceSeconds: 8 * 60 + 12,
                  subscriptionID: "claude-team", sessionID: "6fbc7a17",
                  title: "Add HPI and ROS editors on the canvas note", surface: "terminal",
                  tty: "ttys002", stateSince: at(-1)),
            Agent(pid: 6544, tool: "claude", project: "docs",
                  cwd: "/Users/j/docs", state: "idle",
                  action: nil, sinceSeconds: 3 * 3600,
                  subscriptionID: "claude-max", sessionID: "45bdacb7",
                  title: "Draft the onboarding call follow-up", surface: "desktop",
                  hostSessionID: "local_e9459081-1ce1-43f0-a488-93d99d6512ad",
                  stateSince: at(-12)),
            Agent(pid: 7310, tool: "claude", project: "agent-hud",
                  cwd: "/Users/j/agent-hud", state: "idle",
                  action: nil, sinceSeconds: 2 * 3600,
                  subscriptionID: "claude-max", sessionID: "c567cbb1",
                  title: "Fix pr-watch false failure on superseded runs", surface: "terminal",
                  tty: "ttys007", stateSince: at(-47)),
            Agent(pid: 7402, tool: "claude", project: "agents",
                  cwd: "/Users/j/.agents", state: "idle",
                  action: nil, sinceSeconds: 9 * 3600,
                  subscriptionID: "claude-max", sessionID: "2d858f30",
                  title: "Seat mod charter guards", surface: "terminal",
                  tty: "ttys009", stateSince: at(-5 * 60)),
            Agent(pid: 5140, tool: "codex", project: "agent-hud",
                  cwd: "/Users/j/agent-hud", state: "working",
                  action: "running swift build", sinceSeconds: 44,
                  subscriptionID: "codex"),
            Agent(pid: 5602, tool: "opencode", project: "docs",
                  cwd: "/Users/j/docs", state: "idle",
                  action: nil, sinceSeconds: 61 * 60,
                  subscriptionID: nil),
        ]

        let value = ValueBlock(
            todayUSD: 182,
            monthUSD: 3140,
            subsCostUSD: 250,
            multiple: 12.6,
            bySub: [
                "claude-team": SubValue(todayUSD: 120, monthUSD: 2100),
                "claude-max": SubValue(todayUSD: 22, monthUSD: 480),
                "codex": SubValue(todayUSD: 40, monthUSD: 560),
            ]
        )

        // Agrees with the subscriptions above: the personal Max is the signed-in
        // plan, so its slot is the active one. The badge and this section are one
        // fact through two paths and the sample must not have them disagree.
        let swap = SwapBlock(
            activeSlot: 1,
            accounts: [
                SwapAccount(slot: 1, alias: "personal", email: "j@home.com",
                            organizationUuid: "org-max", subscriptionID: "claude-max",
                            active: true),
                SwapAccount(slot: 2, alias: "team", email: "j@carepilot.com",
                            organizationUuid: "org-team", subscriptionID: "claude-team",
                            active: false),
            ],
            auto: SwapAuto(running: true, threshold: 90)
        )

        return HUDSnapshot(
            version: 4,
            generatedAt: previewNow,
            subscriptions: [personal, team, codex],
            agents: agents,
            value: value,
            soonestReset: SoonestReset(subscriptionID: "codex", kind: "session_5h", resetsAt: at(38)),
            setup: .sampleWithProblems,
            swap: swap,
            staticFindings: .sampleDue,
            decisions: .sampleWaiting
        )
    }()
}

// The decision page in the three states the card draws: cards waiting, nothing
// waiting (no row), and a page that is not running (the row gives its fix).
// Made-up card text only.
extension DecisionsBlock {
    static let sampleWaiting = DecisionsBlock(
        count: 3,
        oldest: [
            DecisionSummary(title: "Which name fits the new settings widget?",
                            type: "Pick a name", session: "widget naming"),
            DecisionSummary(title: "Keep the old export format for one more release?",
                            type: nil, session: "export cleanup"),
            DecisionSummary(title: "Run the full suite before the merge?",
                            type: "QA check", session: "test pass"),
        ],
        state: .ok
    )

    static let sampleNoneWaiting = DecisionsBlock(count: 0, state: .ok)

    static let samplePageDown = DecisionsBlock(
        count: 0,
        state: .pageDown,
        problemCode: "not_running",
        fix: "In a terminal, in the page's folder, run:",
        fixCommand: "corepack pnpm start"
    )
}

// The setup block in both of its interesting states. Problems are the sample the
// preview render uses, since a card is only worth reviewing in the state that
// has something to show.
extension SetupBlock {
    static let sampleWithProblems = SetupBlock(
        version: 1,
        generatedAt: HUDSnapshot.previewNow.addingTimeInterval(-12),
        problems: 2,
        sections: [
            .ok("shared instructions, skills and memory are linked into the repo", "links", "8 links"),
            .ok("Codex has a link for every skill, and none left over", "codex skills", "15 skills"),
            SetupSectionResult(
                title: "every Claude account behaves the same",
                label: "accounts",
                summary: "model",
                status: "problem",
                results: [SetupResult(
                    status: "problem",
                    message: ".claude-team differs from ~/.claude in: model",
                    fix: "decide which is right, apply it to both, then",
                    fixCommand: "bin/capture.sh"
                )]
            ),
            .ok("every harness wakes the memory", "memory", "3 harnesses"),
            .ok("every CLI the instructions promise is installed", "CLI contract", "12 on PATH"),
            .ok("every shared MCP server is registered in both harnesses", "MCP contract", "5 in both"),
            SetupSectionResult(
                title: "everything the manifest tracks is captured",
                label: "captured",
                summary: "3 files",
                status: "problem",
                results: [SetupResult(
                    status: "problem",
                    message: "the machine is ahead of the repo for: .claude/settings.json, .codex/config.toml, .copilot/config.json",
                    fix: "",
                    fixCommand: "bin/capture.sh"
                )]
            ),
            .ok("the repo is committed and pushed", "pushed", "main"),
        ]
    )

    static let sampleAllClear = SetupBlock(
        version: 1,
        generatedAt: HUDSnapshot.previewNow.addingTimeInterval(-12),
        problems: 0,
        sections: sampleWithProblems.sections.map {
            SetupSectionResult(title: $0.title, label: $0.label,
                               summary: $0.summary, status: "ok", results: [])
        }
    )
}

// Static findings past the send threshold, and a workspace with none.
extension StaticBlock {
    static let sampleDue = StaticBlock(
        generatedAt: HUDSnapshot.previewNow.addingTimeInterval(-90),
        score: 102,
        band: "CRITICAL",
        count: 34,
        fixLink: URL(string: "claude://code/new?q=raya%20please%20fix%0A&folder=%2FUsers%2Fyou%2Fpitch")
    )

    static let sampleClear = StaticBlock(
        generatedAt: HUDSnapshot.previewNow.addingTimeInterval(-90),
        score: 0, band: "CLEAR", count: 0, fixLink: nil
    )
}

extension SetupSectionResult {
    static func ok(_ title: String, _ label: String, _ summary: String) -> SetupSectionResult {
        SetupSectionResult(title: title, label: label, summary: summary, status: "ok",
                           results: [SetupResult(status: "ok", message: summary)])
    }
}

// A day when nothing is wrong: the state the setup panel is in almost always,
// and a different layout rather than the same one with fewer rows. The menu bar
// shows no dot at all here.
extension HUDSnapshot {
    public static let sampleAllClear: HUDSnapshot = {
        let s = HUDSnapshot.sample
        return HUDSnapshot(
            version: s.version,
            generatedAt: s.generatedAt,
            subscriptions: s.subscriptions,
            agents: s.agents,
            value: s.value,
            soonestReset: s.soonestReset,
            setup: .sampleAllClear,
            swap: s.swap,
            staticFindings: .sampleClear,
            decisions: .sampleNoneWaiting
        )
    }()

    /// The problems sample with the decision page down: the row says so and
    /// gives the command that starts it.
    public static let sampleDecisionsDown: HUDSnapshot = {
        let s = HUDSnapshot.sample
        return HUDSnapshot(
            version: s.version,
            generatedAt: s.generatedAt,
            subscriptions: s.subscriptions,
            agents: s.agents,
            value: s.value,
            soonestReset: s.soonestReset,
            setup: s.setup,
            swap: s.swap,
            staticFindings: s.staticFindings,
            decisions: .samplePageDown
        )
    }()
}
