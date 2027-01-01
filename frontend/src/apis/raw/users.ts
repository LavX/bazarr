/* eslint-disable camelcase -- API payloads mirror backend JSON keys. */
import type { Permission } from "@/types/session";
import BaseApi from "./base";

export interface UserAccount {
  id: number;
  username: string;
  role_id: number;
  role_slug: string;
  role_name: string;
  permissions: Permission[];
  enabled: boolean;
  is_bootstrap: boolean;
  has_password: boolean;
  api_key_prefix: string;
  needs_key_rotation?: boolean;
  created_at: string | null;
  updated_at: string | null;
  last_used_at: string | null;
  last_login_at: string | null;
}

export interface RoleItem {
  id: number;
  slug: string;
  name: string;
  permissions: Permission[];
  builtin: boolean;
  user_count: number;
}

export interface PermissionMeta {
  name: Permission;
  description: string;
  implies: Permission[];
}

export interface CreateUserRequest {
  username: string;
  role_id: number;
  password?: string;
  enabled?: boolean;
}

export interface UpdateUserRequest {
  role_id?: number;
  enabled?: boolean;
  password?: string;
}

export interface UserMutationResult {
  data: UserAccount;
  api_key?: string;
}

export interface CreateRoleRequest {
  name: string;
  permissions: Permission[];
  slug?: string;
}

export interface UpdateRoleRequest {
  name?: string;
  permissions?: Permission[];
  slug?: string;
}

export interface EnableSigninRequest {
  username?: string;
  password: string;
}

export interface OwnApiKeyResult {
  api_key: string;
  api_key_prefix: string;
}

class UsersApi extends BaseApi {
  constructor() {
    super("/system");
  }

  async list() {
    const response = await this.get<{ data: UserAccount[] }>("/users");
    return response.data;
  }

  async create(body: CreateUserRequest) {
    const response = await this.postRaw<UserMutationResult>("/users", body);
    return response.data;
  }

  async update(id: number, body: UpdateUserRequest) {
    const response = await this.patchRaw<{ data: UserAccount }>(
      `/users/${id}`,
      body,
    );
    return response.data.data;
  }

  async remove(id: number) {
    await this.delete(`/users/${id}`);
  }

  async rotateKey(id: number) {
    const response = await this.postRaw<UserMutationResult>(
      `/users/${id}/api-key/rotate`,
      {},
    );
    return response.data;
  }

  async roles() {
    return this.get<{ data: RoleItem[]; permissions: PermissionMeta[] }>(
      "/roles",
    );
  }

  async createRole(body: CreateRoleRequest) {
    const response = await this.postRaw<{ data: RoleItem }>("/roles", body);
    return response.data.data;
  }

  async updateRole(id: number, body: UpdateRoleRequest) {
    const response = await this.patchRaw<{ data: RoleItem }>(
      `/roles/${id}`,
      body,
    );
    return response.data.data;
  }

  async deleteRole(id: number) {
    await this.delete(`/roles/${id}`);
  }

  async enableSignin(body: EnableSigninRequest) {
    const data: Record<string, string> = { password: body.password };
    if (body.username !== undefined && body.username.trim() !== "") {
      data.username = body.username.trim();
    }
    await this.post("/account", data, { action: "enable_signin" });
  }

  async changeOwnPassword(currentPassword: string, newPassword: string) {
    await this.postRaw("/session/password", {
      current_password: currentPassword,
      new_password: newPassword,
    });
  }

  async getOwnApiKey() {
    return this.get<OwnApiKeyResult>("/session/api-key");
  }

  async rotateOwnApiKey() {
    const response = await this.postRaw<OwnApiKeyResult>(
      "/session/api-key/rotate",
      {},
    );
    return response.data;
  }
}

export default new UsersApi();
