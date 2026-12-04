document.addEventListener("DOMContentLoaded", () => {
    // 1. Confirmation modale réutilisable pour réservations, annulations et actions critiques
    const confirmModalEl = document.getElementById("stConfirmModal");
    if (confirmModalEl && typeof bootstrap !== "undefined") {
        const confirmModal = new bootstrap.Modal(confirmModalEl);
        const titleEl = document.getElementById("stConfirmModalTitle");
        const bodyEl = document.getElementById("stConfirmModalBody");
        const submitBtn = document.getElementById("stConfirmModalSubmit");
        let pendingForm = null;

        document.addEventListener("click", (event) => {
            const trigger = event.target.closest("[data-confirm-form]");
            if (!trigger) return;
            event.preventDefault();
            pendingForm = trigger.closest("form");
            if (!pendingForm) return;

            titleEl.textContent = trigger.dataset.confirmTitle || "Confirmation requise";
            bodyEl.textContent = trigger.dataset.confirmMessage || "Voulez-vous confirmer cette action ?";
            submitBtn.textContent = trigger.dataset.confirmBtn || "Confirmer";
            submitBtn.className = "btn " + (trigger.dataset.confirmVariant || "btn-primary");
            confirmModal.show();
        });

        submitBtn.addEventListener("click", () => {
            if (pendingForm) {
                const formToSubmit = pendingForm;
                pendingForm = null;
                confirmModal.hide();
                formToSubmit.submit();
            }
        });
    }

    // 2. Compte à rebours de priorité (Europe/Brussels)
    const countdownEl = document.getElementById("stPriorityCountdown");
    if (countdownEl && countdownEl.dataset.deadline) {
        const deadlineMs = Date.parse(countdownEl.dataset.deadline);
        const updateCountdown = () => {
            const diff = deadlineMs - Date.now();
            if (isNaN(deadlineMs)) return;
            if (diff <= 0) {
                countdownEl.textContent = "Échéance atteinte";
                return;
            }
            const totalMinutes = Math.floor(diff / 60000);
            const days = Math.floor(totalMinutes / (60 * 24));
            const hours = Math.floor((totalMinutes % (60 * 24)) / 60);
            const mins = totalMinutes % 60;
            const parts = [];
            if (days > 0) parts.push(`${days} j`);
            if (hours > 0 || days > 0) parts.push(`${hours} h`);
            parts.push(`${mins} min`);
            countdownEl.textContent = `Reste ${parts.join(" ")}`;
        };
        updateCountdown();
        setInterval(updateCountdown, 30000);
    }

    // 3. Copie rapide du lien d'invitation dans l'administration
    document.querySelectorAll("[data-copy-target]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const input = document.querySelector(btn.dataset.copyTarget);
            if (!input) return;
            navigator.clipboard?.writeText(input.value).then(() => {
                const original = btn.innerHTML;
                btn.innerHTML = '<i class="bi bi-check2 me-1"></i>Copié';
                setTimeout(() => {
                    btn.innerHTML = original;
                }, 2000);
            });
        });
    });
});
