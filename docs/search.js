const samples = [
  {
    source: "billing.txt",
    keywords: "invoice billing download pdf payments",
    text: "Workspace admins can download invoices from Settings > Billing > Invoice history. Select the month and choose Download PDF.",
  },
  {
    source: "billing.txt",
    keywords: "billing contact email address receipts",
    text: "To update the billing email, open Settings > Billing > Billing contact. The new address receives future invoices.",
  },
  {
    source: "account.txt",
    keywords: "password reset forgot account sign in login credentials",
    text: "To reset your password, select Forgot password on the sign-in page. Enter the email you use for your workspace. The reset link expires after 30 minutes.",
  },
  {
    source: "account.txt",
    keywords: "reset email missing inbox spam",
    text: "If the reset email does not arrive, check your spam folder and verify that you entered your workspace email before requesting another link.",
  },
  {
    source: "members.txt",
    keywords: "invite teammate add member role workspace",
    text: "Workspace admins can invite a teammate from Settings > Members. Select Invite member, enter their email, and choose a role.",
  },
  {
    source: "members.txt",
    keywords: "invite invitation expired expires resend pending how long",
    text: "Pending invitations expire after seven days. An admin can resend an invitation from the Members page.",
  },
  {
    source: "GS5001-IntroducingLibreOffice.pdf · PDF page 5",
    keywords: "libreoffice native file format open document format odf",
    text: "LibreOffice is a freely available, fully-featured office productivity suite. Its native file format is Open Document Format (ODF).",
  },
];

const stopWords = new Set("a an are can do does for how i in is it my of on the to what where with you your".split(" "));
const form = document.querySelector("#search");
const input = document.querySelector("#question");
const results = document.querySelector("#results");
const status = document.querySelector("#result-status");

function words(text) {
  return new Set((text.toLowerCase().match(/[a-z0-9]+/g) ?? []).filter((word) => !stopWords.has(word)));
}

function showResults(question) {
  const terms = [...words(question)];
  const ranked = samples.map((sample) => {
    const termsInSample = words(sample.keywords + " " + sample.text);
    const score = terms.filter((term) => termsInSample.has(term)).length;
    return { sample, score };
  }).filter(({ score }) => score > 0).sort((a, b) => b.score - a.score).slice(0, 3);

  results.replaceChildren();
  status.textContent = ranked.length
    ? "Matching sample passages"
    : "No matching passages. Try a sample question.";

  for (const { sample } of ranked) {
    const card = document.createElement("article");
    const source = document.createElement("h3");
    const quote = document.createElement("p");
    card.className = "excerpt-window";
    source.className = "excerpt-bar";
    quote.className = "excerpt-code";
    source.textContent = sample.source;
    quote.textContent = sample.text;
    card.append(source, quote);
    results.append(card);
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  showResults(input.value);
});

for (const button of document.querySelectorAll("[data-question]")) {
  button.addEventListener("click", () => {
    input.value = button.dataset.question;
    showResults(input.value);
  });
}
