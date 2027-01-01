/* eslint-disable camelcase -- API payloads mirror backend JSON keys. */
import BaseApi from "./base";

export interface PasskeyItem {
  id: string;
  nickname: string;
  aaguid: string;
  device_type: string;
  backed_up: boolean;
  transports: string[];
  registered_at: string | null;
  last_used_at: string | null;
}

export interface PasskeyListResponse {
  rp_id: string;
  passkey_user_id: string;
  username: string;
  credentials: PasskeyItem[];
}

export interface PasskeyAuthResult {
  authenticated: boolean;
  user: {
    id: number;
    username: string;
  };
}

class PasskeysApi extends BaseApi {
  constructor() {
    super("/system");
  }

  async list() {
    return this.get<PasskeyListResponse>("/passkeys");
  }

  async beginRegistration() {
    const response = await this.postRaw<Record<string, unknown>>(
      "/passkeys/register/options",
      {},
      undefined,
      undefined,
      { inlineErrors: true },
    );
    return response.data;
  }

  async finishRegistration(
    credential: Record<string, unknown>,
    nickname?: string,
  ) {
    const response = await this.postRaw<{ data: PasskeyItem }>(
      "/passkeys/register/verify",
      { credential, nickname: nickname ?? "" },
      undefined,
      undefined,
      { inlineErrors: true },
    );
    return response.data.data;
  }

  async rename(id: string, nickname: string) {
    const response = await this.patchRaw<{ data: PasskeyItem }>(
      `/passkeys/${encodeURIComponent(id)}`,
      { nickname },
      undefined,
      { inlineErrors: true },
    );
    return response.data.data;
  }

  async remove(id: string) {
    await this.delete(
      `/passkeys/${encodeURIComponent(id)}`,
      undefined,
      undefined,
      {
        inlineErrors: true,
      },
    );
  }

  async beginAuthentication() {
    const response = await this.postRaw<Record<string, unknown>>(
      "/passkeys/authenticate/options",
      {},
      undefined,
      undefined,
      { inlineErrors: true, publicProbe: true },
    );
    return response.data;
  }

  async finishAuthentication(credential: Record<string, unknown>) {
    const response = await this.postRaw<PasskeyAuthResult>(
      "/passkeys/authenticate/verify",
      { credential },
      undefined,
      undefined,
      { inlineErrors: true, signingIn: true },
    );
    return response.data;
  }

  async beginReauth() {
    const response = await this.postRaw<Record<string, unknown>>(
      "/passkeys/reauth/options",
      {},
      undefined,
      undefined,
      { inlineErrors: true },
    );
    return response.data;
  }

  async confirmWithPasskey(credential: Record<string, unknown>) {
    await this.postRaw(
      "/account/confirm",
      { passkey_credential: credential },
      undefined,
      undefined,
      { inlineErrors: true },
    );
  }
}

export default new PasskeysApi();
