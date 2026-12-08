"use client";

/**
 * 登录页 VM：表单态 + 提交 + 登录后跳转。
 *
 * 之前这段在 `app/login/page.tsx` 里。登录是唯一「页面自己发请求」的豁免理由曾让人
 * 跳过 feature —— 但鉴权恰恰最该有测试：失败文案、loading 卡死、跳转目标都是行为。
 */

import { useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/api";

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
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setLoading(true);
    setError("");
    try {
      await api.login(username, password);
      router.push("/workbench/dashboard");
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setLoading(false);
    }
  };

  return { username, password, error, loading, onUsernameChange: setUsername, onPasswordChange: setPassword, onSubmit };
}
