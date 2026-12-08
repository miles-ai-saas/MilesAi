"use client";

/** 管理后台登录页 VM：表单态 + 提交 + 登录后跳转去向。 */

import { useState, type FormEvent } from "react";
import { adminApi } from "@/lib/api";
import { redirectToHome } from "@/lib/auth-store";

export type LoginPageVm = {
  username: string;
  password: string;
  error: string;
  loading: boolean;
  onUsernameChange: (value: string) => void;
  onPasswordChange: (value: string) => void;
  onSubmit: (event: FormEvent) => Promise<void>;
};

export function useLoginPage(): LoginPageVm {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setLoading(true);
    setError("");
    try {
      await adminApi.login(username, password);
      redirectToHome();
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setLoading(false);
    }
  };

  return { username, password, error, loading, onUsernameChange: setUsername, onPasswordChange: setPassword, onSubmit };
}
