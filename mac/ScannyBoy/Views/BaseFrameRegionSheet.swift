import AppKit
import SwiftUI

/// Selects the area of clear film base on a base frame whose rebate is only
/// a strip — an ordinary negative's edge rather than a frame of leader. The
/// operator drags a rectangle over the NEF's embedded preview; Measure hands
/// it on as a `BaseFrameRegion` for `roll set-base-frame --region`.
///
/// The preview is ImageIO's, with the camera's orientation applied, and the
/// CLI's decode applies the same orientation, so a fraction of one is the
/// same piece of film in the other.
struct BaseFrameRegionSheet: View {
    let frameURL: URL
    let onMeasure: (BaseFrameRegion) -> Void

    @Environment(\.dismiss) private var dismiss
    @Environment(\.displayScale) private var displayScale
    @State private var preview: Thumbnail?
    @State private var hasFinishedLoading = false
    /// The drawn rectangle in fractions of the preview, origin top-left.
    @State private var selection: CGRect?

    /// Bounds the decoded preview, in points; the picture is drawn fitted
    /// to whatever room the sheet has, so this only sets how sharp it is.
    private static let previewSize = CGSize(width: 2000, height: 1500)

    /// Room the sheet's header, instructions and button row take around
    /// the picture, so the whole sheet — not just the picture — fits.
    nonisolated private static let chromeHeight: CGFloat = 130
    nonisolated private static let chromeWidth: CGFloat = 40

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Select Clear Film Base")
                .font(.headline)
            Text(Self.instructions)
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            previewArea
                .frame(
                    minWidth: 480, idealWidth: Self.idealPreviewAreaSize.width,
                    maxWidth: .infinity,
                    minHeight: 320, idealHeight: Self.idealPreviewAreaSize.height,
                    maxHeight: .infinity
                )
            HStack {
                Text(frameURL.lastPathComponent)
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                Spacer()
                Button("Cancel", role: .cancel) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("Measure") {
                    guard let region = selectedRegion else { return }
                    onMeasure(region)
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
                .disabled(selectedRegion == nil)
            }
        }
        .padding(20)
        .task(id: frameURL) {
            let url = frameURL
            let size = Self.previewSize
            let scale = displayScale
            preview = await Task.detached {
                ThumbnailLoader.embeddedPreview(url: url, pointSize: size, scale: scale)
            }.value
            hasFinishedLoading = true
        }
    }

    private var selectedRegion: BaseFrameRegion? {
        selection.flatMap(BaseFrameRegion.init(normalizedRect:))
    }

    @ViewBuilder
    private var previewArea: some View {
        if let preview {
            GeometryReader { proxy in
                let size = Self.fittedSize(of: preview.image.size, in: proxy.size)
                Image(nsImage: preview.image)
                    .resizable()
                    .frame(width: size.width, height: size.height)
                    // The picture is the overlay's whole extent, so the
                    // overlay's coordinates are the picture's.
                    .overlay {
                        selectionOverlay(in: size)
                            .contentShape(Rectangle())
                            .gesture(drawGesture(in: size))
                    }
                    .position(x: proxy.size.width / 2, y: proxy.size.height / 2)
            }
        } else if hasFinishedLoading {
            ContentUnavailableView(
                "No Preview",
                systemImage: "photo",
                description: Text("This file has no embedded preview to select an area on.")
            )
        } else {
            ProgressView()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    /// The largest size with `imageSize`'s aspect ratio that fits in
    /// `available` — the whole picture, never cropped and never beyond the
    /// room the sheet has.
    nonisolated static func fittedSize(of imageSize: CGSize, in available: CGSize) -> CGSize {
        guard imageSize.width > 0, imageSize.height > 0,
            available.width > 0, available.height > 0
        else { return .zero }
        let scale = min(available.width / imageSize.width, available.height / imageSize.height)
        return CGSize(width: imageSize.width * scale, height: imageSize.height * scale)
    }

    /// The picture area's preferred size: most of the screen the sheet
    /// opens on, less the sheet's own chrome, so the entire picture is on
    /// screen at once.
    private static var idealPreviewAreaSize: CGSize {
        idealPreviewAreaSize(in: NSScreen.main?.visibleFrame.size ?? CGSize(width: 1280, height: 800))
    }

    nonisolated static func idealPreviewAreaSize(in screen: CGSize) -> CGSize {
        CGSize(
            width: max(480, screen.width * 0.85 - chromeWidth),
            height: max(320, screen.height * 0.85 - chromeHeight)
        )
    }

    private func selectionOverlay(in size: CGSize) -> some View {
        let rect = selection.map { Self.denormalized($0, in: size) } ?? .zero
        return ZStack {
            Color.clear
            if selection != nil {
                Path { $0.addRect(rect) }
                    .fill(Color.accentColor.opacity(0.2))
                Path { $0.addRect(rect) }
                    .stroke(Color.accentColor, lineWidth: 2)
            }
        }
    }

    private func drawGesture(in size: CGSize) -> some Gesture {
        DragGesture(minimumDistance: 2)
            .onChanged { value in
                selection = Self.normalizedRect(
                    from: value.startLocation, to: value.location, in: size
                )
            }
    }

    /// The rectangle spanned by a drag, in fractions of `size` and clamped
    /// to it, so a drag that leaves the picture stops at its edge.
    nonisolated static func normalizedRect(from start: CGPoint, to end: CGPoint, in size: CGSize) -> CGRect? {
        guard size.width > 0, size.height > 0 else { return nil }
        func clamp(_ value: CGFloat) -> CGFloat { min(max(value, 0), 1) }
        let x0 = clamp(min(start.x, end.x) / size.width)
        let x1 = clamp(max(start.x, end.x) / size.width)
        let y0 = clamp(min(start.y, end.y) / size.height)
        let y1 = clamp(max(start.y, end.y) / size.height)
        guard x1 > x0, y1 > y0 else { return nil }
        return CGRect(x: x0, y: y0, width: x1 - x0, height: y1 - y0)
    }

    private static func denormalized(_ rect: CGRect, in size: CGSize) -> CGRect {
        CGRect(
            x: rect.minX * size.width,
            y: rect.minY * size.height,
            width: rect.width * size.width,
            height: rect.height * size.height
        )
    }

    private static let instructions = """
        Drag a rectangle over clear film base only — the rebate along an edge \
        or between frames. Leave out bare light, sprocket holes and the \
        picture. The rebate must fill most of the rectangle.
        """
}
