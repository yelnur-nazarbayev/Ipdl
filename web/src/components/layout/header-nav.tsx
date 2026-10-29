"use client";

import { useTranslations } from "next-intl";
import { NavLink } from "@/components/layout/nav-link";

export function HeaderNav() {
  const t = useTranslations("nav");
  return (
    // На узком экране меню прокручивается; затухание справа показывает, что пунктов больше
    <nav
      aria-label="primary"
      className="flex min-w-0 [scrollbar-width:none] items-center gap-1 overflow-x-auto [mask-image:linear-gradient(to_right,black_80%,transparent)] text-sm whitespace-nowrap sm:[mask-image:none]"
    >
      <NavLink href="/">{t("registry")}</NavLink>
      <NavLink href="/persons/new">{t("newSearch")}</NavLink>
      <NavLink href="/methodology">{t("methodology")}</NavLink>
    </nav>
  );
}
