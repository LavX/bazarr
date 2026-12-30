import "webauthn-polyfills";

export interface PasskeyCapabilities {
  supported: boolean;
  conditionalMediation: boolean;
  conditionalCreate: boolean;
}

const ZERO_AAGUID = "00000000-0000-0000-0000-000000000000";

const KNOWN_AAGUID_PROVIDERS: Record<string, string> = {
  "fbfc3007-154e-4ecc-8c0b-6e020557d7bd": "iCloud Keychain",
  "dd4ec289-e01d-41c9-bb89-70fa845d4bf2": "iCloud Keychain",
  "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4": "Google Password Manager",
  "adce0002-35bc-c60a-648b-0b25f1f05503": "Chrome on Mac",
  "b5397666-4885-aa6b-cebf-e52262a439a2": "Chrome on Android",
  "08987058-cadc-4b81-b6e1-30de50dcbe96": "Windows Hello",
  "9ddd1817-af5a-4672-a2b9-3e3dd95000a9": "Windows Hello",
  "6028b017-b1d4-4c02-b4b3-afcdafc96bb2": "Windows Hello",
  "bada5566-a7aa-401f-bd96-45619a55120d": "1Password",
  "d548826e-79b4-db40-a3d8-11116f7e8349": "Bitwarden",
  "531126d6-e717-415c-9320-3d9aa6981239": "Dashlane",
  "f3809540-7f14-49c1-a8b3-8f813b225541": "Proton Pass",
  "53414d53-554e-4700-0000-000000000000": "Samsung Pass",
  "2fc0579f-8113-47ea-b116-bb5a8db9202a": "YubiKey 5 Series",
  "cb69481e-8ff7-4039-93ec-0a2729a154a8": "YubiKey 5 Series",
  "ee882879-721c-4913-9775-3dfcce97072a": "YubiKey 5 Series",
  "d8522d9f-575b-4866-88a9-ba99fa02f35b": "YubiKey Bio",
  "29a516c4-942c-463c-8928-693275a45432": "KeePassXC",
};

export function aaguidProviderName(aaguid?: string | null): string | null {
  if (!aaguid) return null;
  const normalized = aaguid.trim().toLowerCase();
  if (!normalized || normalized === ZERO_AAGUID) {
    return null;
  }
  return KNOWN_AAGUID_PROVIDERS[normalized] ?? null;
}

export function isWebAuthnAvailable(): boolean {
  return (
    typeof window !== "undefined" &&
    window.isSecureContext === true &&
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator !== "undefined" &&
    typeof navigator.credentials !== "undefined"
  );
}

interface ExtendedPublicKeyCredential {
  getClientCapabilities?: () => Promise<Record<string, boolean>>;
  isConditionalMediationAvailable?: () => Promise<boolean>;
  parseCreationOptionsFromJSON?: (
    json: Record<string, unknown>,
  ) => PublicKeyCredentialCreationOptions;
  parseRequestOptionsFromJSON?: (
    json: Record<string, unknown>,
  ) => PublicKeyCredentialRequestOptions;
  signalUnknownCredential?: (options: {
    rpId: string;
    credentialId: string;
  }) => Promise<void>;
  signalAllAcceptedCredentials?: (options: {
    rpId: string;
    userId: string;
    allAcceptedCredentialIds: string[];
  }) => Promise<void>;
  signalCurrentUserDetails?: (options: {
    rpId: string;
    userId: string;
    name: string;
    displayName: string;
  }) => Promise<void>;
}

function getPkcStatic(): ExtendedPublicKeyCredential | undefined {
  if (typeof window === "undefined") return undefined;
  return window.PublicKeyCredential as unknown as
    | ExtendedPublicKeyCredential
    | undefined;
}

export async function getPasskeyCapabilities(): Promise<PasskeyCapabilities> {
  if (!isWebAuthnAvailable()) {
    return {
      supported: false,
      conditionalMediation: false,
      conditionalCreate: false,
    };
  }
  const pkc = getPkcStatic();
  try {
    if (typeof pkc?.getClientCapabilities === "function") {
      const caps = await pkc.getClientCapabilities();
      return {
        supported: true,
        conditionalMediation: Boolean(caps.conditionalGet),
        conditionalCreate: Boolean(caps.conditionalCreate),
      };
    }
    const conditionalMediation =
      typeof pkc?.isConditionalMediationAvailable === "function"
        ? await pkc.isConditionalMediationAvailable()
        : false;
    return {
      supported: true,
      conditionalMediation,
      conditionalCreate: false,
    };
  } catch {
    return {
      supported: true,
      conditionalMediation: false,
      conditionalCreate: false,
    };
  }
}

export function parseCreationOptions(
  optionsJson: Record<string, unknown>,
): PublicKeyCredentialCreationOptions {
  const pkc = getPkcStatic();
  if (typeof pkc?.parseCreationOptionsFromJSON === "function") {
    return pkc.parseCreationOptionsFromJSON(optionsJson);
  }
  return optionsJson as unknown as PublicKeyCredentialCreationOptions;
}

export function parseRequestOptions(
  optionsJson: Record<string, unknown>,
): PublicKeyCredentialRequestOptions {
  const pkc = getPkcStatic();
  if (typeof pkc?.parseRequestOptionsFromJSON === "function") {
    return pkc.parseRequestOptionsFromJSON(optionsJson);
  }
  return optionsJson as unknown as PublicKeyCredentialRequestOptions;
}

export function serializeCredential(
  credential: Credential | null,
): Record<string, unknown> {
  if (!credential) {
    throw new Error("No passkey credential returned by authenticator.");
  }
  const maybeWithToJson = credential as unknown as {
    toJSON?: () => Record<string, unknown>;
  };
  if (typeof maybeWithToJson.toJSON === "function") {
    return maybeWithToJson.toJSON();
  }
  return credential as unknown as Record<string, unknown>;
}

export async function signalUnknownCredential(
  rpId: string,
  credentialId: string,
): Promise<void> {
  if (!rpId || !credentialId || !isWebAuthnAvailable()) return;
  const pkc = getPkcStatic();
  if (typeof pkc?.signalUnknownCredential !== "function") return;
  try {
    await pkc.signalUnknownCredential({ rpId, credentialId });
  } catch (err) {
    // Signal API is not supported on all browsers (e.g. Firefox); degrade quietly.
    // eslint-disable-next-line no-console
    console.warn("PublicKeyCredential.signalUnknownCredential failed:", err);
  }
}

export async function signalAllAcceptedCredentials(
  rpId: string,
  userId: string,
  allAcceptedCredentialIds: string[],
): Promise<void> {
  if (!rpId || !userId || !isWebAuthnAvailable()) return;
  const pkc = getPkcStatic();
  if (typeof pkc?.signalAllAcceptedCredentials !== "function") return;
  try {
    await pkc.signalAllAcceptedCredentials({
      rpId,
      userId,
      allAcceptedCredentialIds,
    });
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn(
      "PublicKeyCredential.signalAllAcceptedCredentials failed:",
      err,
    );
  }
}

export async function signalCurrentUserDetails(
  rpId: string,
  userId: string,
  name: string,
  displayName: string,
): Promise<void> {
  if (!rpId || !userId || !name || !isWebAuthnAvailable()) return;
  const pkc = getPkcStatic();
  if (typeof pkc?.signalCurrentUserDetails !== "function") return;
  try {
    await pkc.signalCurrentUserDetails({
      rpId,
      userId,
      name,
      displayName,
    });
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn("PublicKeyCredential.signalCurrentUserDetails failed:", err);
  }
}
