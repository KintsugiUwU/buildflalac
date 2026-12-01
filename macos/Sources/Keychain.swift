import Foundation
import Security

/// The Jellyfin API key in this Mac's login Keychain: a generic password with service
/// "flalac-jellyfin" and the Jellyfin user as account. It is never written anywhere else.
/// The ListenBrainz token is kept the same way, under its own service.
enum Keychain {
    static let service = "flalac-jellyfin"
    static let label = "flalac Jellyfin API key"
    static let listenBrainzService = "flalac-listenbrainz"
    static let listenBrainzLabel = "flalac ListenBrainz token"
    /// The account the ListenBrainz token is saved under (there is one token per Mac user).
    static let listenBrainzAccount = "token"

    struct Failure: Error, Equatable {
        var status: OSStatus

        var message: String {
            let text = SecCopyErrorMessageString(status, nil) as String? ?? "Error \(status)"
            return "Keychain: \(text)"
        }
    }

    /// The key saved for `account`, or nil when there is none.
    static func key(for account: String, service: String = Keychain.service) throws -> String? {
        var query = baseQuery(account, service: service)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        switch status {
        case errSecSuccess:
            guard let data = item as? Data else { return nil }
            return String(decoding: data, as: UTF8.self)
        case errSecItemNotFound:
            return nil
        default:
            throw Failure(status: status)
        }
    }

    /// Saves the key for `account`, replacing the one saved before.
    static func setKey(_ key: String, for account: String, service: String = Keychain.service,
                       label: String = Keychain.label) throws {
        let data = Data(key.utf8)
        let update = SecItemUpdate(baseQuery(account, service: service) as CFDictionary,
                                   [kSecValueData as String: data] as CFDictionary)
        switch update {
        case errSecSuccess:
            return
        case errSecItemNotFound:
            var item = baseQuery(account, service: service)
            item[kSecAttrLabel as String] = label
            item[kSecValueData as String] = data
            let status = SecItemAdd(item as CFDictionary, nil)
            if status != errSecSuccess {
                throw Failure(status: status)
            }
        default:
            throw Failure(status: update)
        }
    }

    static func deleteKey(for account: String, service: String = Keychain.service) throws {
        let status = SecItemDelete(baseQuery(account, service: service) as CFDictionary)
        if status != errSecSuccess, status != errSecItemNotFound {
            throw Failure(status: status)
        }
    }

    private static func baseQuery(_ account: String, service: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }
}
