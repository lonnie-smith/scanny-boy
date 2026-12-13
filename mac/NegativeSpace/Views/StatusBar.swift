import SwiftUI

/// A thin bar along the bottom of the workspace that says what the app is
/// doing — "Rotating 5 negatives… 2 of 5" — so a batch over a
/// multi-selection never looks frozen. It reads `AppActivity`, the one
/// derived source of busy state. The bar is always present (reading
/// "Ready" when idle) so its appearance never resizes the workspace and
/// reflows the preview mid-edit.
struct StatusBar: View {
    let activity: AppActivity

    var body: some View {
        let text = activity.statusText
        let progress = activity.statusProgress
        VStack(spacing: 0) {
            Divider()
            HStack(spacing: 10) {
                if let text {
                    ProgressView()
                        .controlSize(.mini)
                    Text(text)
                        .lineLimit(1)
                    if let progress, progress.total > 1 {
                        ProgressView(
                            value: Double(progress.completed), total: Double(progress.total)
                        )
                        .frame(width: 160)
                        Text("\(progress.completed) of \(progress.total)")
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                } else {
                    Text("Ready")
                        .foregroundStyle(.secondary)
                }
                Spacer()
            }
            .font(.callout)
            .padding(.horizontal, 16)
            .frame(height: 24)
        }
        .background(.bar)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Self.accessibilityLabel(text: text ?? "Ready", progress: progress))
    }

    static func accessibilityLabel(text: String, progress: (completed: Int, total: Int)?) -> String {
        guard let progress, progress.total > 1 else { return text }
        return "\(text) \(progress.completed) of \(progress.total)"
    }
}
