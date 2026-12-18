class BusinessRuleError(Exception):
    """Erreur métier levée lors de la validation serveur d'une règle Smart Telework."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class AbsenceConflictError(BusinessRuleError):
    """Erreur levée lorsqu'une absence recouvre des réservations confirmées sans décision explicite."""

    def __init__(self, message: str, existing_reservations: list):
        self.existing_reservations = existing_reservations
        super().__init__("ABSENCE_RESERVATION_CONFLICT", message)


class HolidayConflictError(BusinessRuleError):
    """Erreur levée lorsqu'un jour férié bloquant recouvre des réservations existantes sans décision explicite."""

    def __init__(self, message: str, existing_reservations: list):
        self.existing_reservations = existing_reservations
        super().__init__("HOLIDAY_RESERVATION_CONFLICT", message)
