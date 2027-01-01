import { showNotification } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AxiosError } from "axios";
import { QueryKeys } from "@/apis/queries/keys";
import api from "@/apis/raw";
import apiClient from "@/apis/raw/client";
import { inlineWhen } from "@/apis/raw/inlineWrites";
import type {
  CreateRoleRequest,
  CreateUserRequest,
  EnableSigninRequest,
  UpdateRoleRequest,
  UpdateUserRequest,
} from "@/apis/raw/users";
import { readSession, SESSION_QUERY_KEY } from "@/utilities/permissions";
import { usePermissions } from "./session";

const usersKey = [QueryKeys.Users] as const;
const rolesKey = [QueryKeys.Roles] as const;

export function getUsersErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof AxiosError) {
    const data = error.response?.data as { message?: string } | undefined;
    if (typeof data?.message === "string" && data.message.trim()) {
      return data.message;
    }
  }
  return fallback;
}

export function useUsers(enabled = true) {
  const { can } = usePermissions();
  return useQuery({
    queryKey: usersKey,
    queryFn: () => api.users.list(),
    enabled: enabled && can("admin"),
  });
}

export function useRoles(enabled = true) {
  const { can } = usePermissions();
  return useQuery({
    queryKey: rolesKey,
    queryFn: () => api.users.roles(),
    enabled: enabled && can("admin"),
  });
}

export function useCreateUser() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "create"],
    mutationFn: inlineWhen(true, (body: CreateUserRequest) =>
      api.users.create(body),
    ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: usersKey });
      void client.invalidateQueries({ queryKey: rolesKey });
    },
  });
}

export function useUpdateUser() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "update"],
    mutationFn: inlineWhen(
      true,
      ({ id, body }: { id: number; body: UpdateUserRequest }) =>
        api.users.update(id, body),
    ),
    onSuccess: (_updated, { id, body }) => {
      void client.invalidateQueries({ queryKey: usersKey });
      void client.invalidateQueries({ queryKey: rolesKey });
      if (readSession()?.user.id === id) {
        if (body.password) {
          apiClient.reconnectSocket();
        }
        void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
      }
    },
    onError: (error) => {
      showNotification({
        color: "red",
        message: getUsersErrorMessage(error, "Could not update user"),
      });
    },
  });
}

export function useDeleteUser() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "delete"],
    mutationFn: inlineWhen(true, (id: number) => api.users.remove(id)),
    onSuccess: () => {
      showNotification({ color: "green", message: "User deleted" });
      void client.invalidateQueries({ queryKey: usersKey });
      void client.invalidateQueries({ queryKey: rolesKey });
    },
    onError: (error) => {
      showNotification({
        color: "red",
        message: getUsersErrorMessage(error, "Could not delete user"),
      });
    },
  });
}

export function useRotateUserKey() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "rotate-key"],
    mutationFn: inlineWhen(true, (id: number) => api.users.rotateKey(id)),
    onSuccess: (result, id) => {
      if (readSession()?.user.id === id) {
        if (result.api_key) {
          apiClient.setApiKey(result.api_key);
        }
        apiClient.reconnectSocket();
        void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
      }
      void client.invalidateQueries({ queryKey: usersKey });
    },
    onError: (error) => {
      showNotification({
        color: "red",
        message: getUsersErrorMessage(error, "Could not rotate API key"),
      });
    },
  });
}

export function useCreateRole() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...rolesKey, QueryKeys.Actions, "create"],
    mutationFn: inlineWhen(true, (body: CreateRoleRequest) =>
      api.users.createRole(body),
    ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: rolesKey });
    },
  });
}

export function useUpdateRole() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...rolesKey, QueryKeys.Actions, "update"],
    mutationFn: inlineWhen(
      true,
      ({ id, body }: { id: number; body: UpdateRoleRequest }) =>
        api.users.updateRole(id, body),
    ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: rolesKey });
      void client.invalidateQueries({ queryKey: usersKey });
      void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
    },
  });
}

export function useDeleteRole() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...rolesKey, QueryKeys.Actions, "delete"],
    mutationFn: inlineWhen(true, (id: number) => api.users.deleteRole(id)),
    onSuccess: () => {
      showNotification({ color: "green", message: "Role deleted" });
      void client.invalidateQueries({ queryKey: rolesKey });
    },
  });
}

export function useEnableSignin() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "enable-signin"],
    mutationFn: inlineWhen(true, (body: EnableSigninRequest) =>
      api.users.enableSignin(body),
    ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
      void client.invalidateQueries({ queryKey: usersKey });
    },
  });
}

export function useChangeOwnPassword() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "change-own-password"],
    mutationFn: inlineWhen(
      true,
      ({
        currentPassword,
        newPassword,
      }: {
        currentPassword: string;
        newPassword: string;
      }) => api.users.changeOwnPassword(currentPassword, newPassword),
    ),
    onSuccess: () => {
      showNotification({ color: "green", message: "Password updated" });
      apiClient.reconnectSocket();
      void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
    },
  });
}

export function useOwnApiKey() {
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "own-api-key"],
    mutationFn: inlineWhen(true, () => api.users.getOwnApiKey()),
  });
}

export function useRotateOwnApiKey() {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...usersKey, QueryKeys.Actions, "rotate-own-api-key"],
    mutationFn: inlineWhen(true, () => api.users.rotateOwnApiKey()),
    onSuccess: (result) => {
      if (result.api_key) {
        apiClient.setApiKey(result.api_key);
      }
      apiClient.reconnectSocket();
      void client.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
    },
  });
}
