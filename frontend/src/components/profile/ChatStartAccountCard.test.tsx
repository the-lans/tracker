import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { ChatStartAccountCard } from "./ChatStartAccountCard";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { makeUser, makeLlmAccount } from "@/test/factories";
import { LlmAccountStatus } from "@/lib/types";

test("настройка чатов использует общий выбор своих аккаунтов и автоматический режим", async ({ api }) => {
  const profile=makeUser();
  api.respond("GET /profile",profile);
  api.respond("GET /llm-accounts",[
    makeLlmAccount({id:"a1",label:"Мой аккаунт",created_by:profile.id}),
    makeLlmAccount({id:"a2",label:"Чужой аккаунт",created_by:"other"}),
    makeLlmAccount({id:"a3",label:"Выключенный",status:LlmAccountStatus.DISABLED,created_by:profile.id}),
  ]);
  api.respond("PUT /profile/chat-start-account",(body:unknown)=>({...profile,chat_start_llm_account_id:(body as {account_id:string|null}).account_id}));
  const {user}=renderWithProviders(<ChatStartAccountCard />);
  const trigger=await screen.findByRole("combobox",{name:"Стартовый LLM-аккаунт для чатов"});
  expect(trigger).toHaveTextContent("Автоматически");
  await user.click(trigger);
  expect((await screen.findAllByRole("option")).map(item=>item.textContent)).toEqual(["Автоматически","Мой аккаунт"]);
  await user.click(screen.getByRole("option",{name:"Мой аккаунт"}));
  await expect.poll(()=>trigger).toHaveTextContent("Мой аккаунт");
  await user.click(trigger);
  await user.click(screen.getByRole("option",{name:"Автоматически"}));
  await expect.poll(()=>trigger).toHaveTextContent("Автоматически");
  expect(api.mutations().map(item=>item.body)).toEqual([{account_id:"a1"},{account_id:null}]);
});
