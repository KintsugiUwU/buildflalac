import Foundation

/// macOS 15 and later ask once whether Flalac may reach devices on the local network, such as
/// a Jellyfin server at home. The engine runs as Flalac, so it gets the same answer, but its
/// first connection fails while the question is still open. The app raises the question when
/// it starts instead, before a sync or a test needs Jellyfin.
enum LocalNetwork {
    /// Asks Jellyfin for its public information, which needs no key; the answer is not used.
    /// Once macOS has the person's answer, it does not ask again and this only reaches Jellyfin.
    static func askAccess(jellyfinURL: String) {
        var address = jellyfinURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while address.hasSuffix("/") {
            address.removeLast()
        }
        guard let url = URL(string: address + "/System/Info/Public"),
              let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https"
        else { return }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
        request.httpMethod = "GET"
        let session = URLSession(configuration: .ephemeral)
        session.dataTask(with: request) { _, _, _ in }.resume()
        session.finishTasksAndInvalidate()  // let go of the session once the request is done
    }
}
