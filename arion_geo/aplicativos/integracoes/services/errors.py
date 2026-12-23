class IntegrationError(Exception):
    """Base domain error with a safe message suitable for the UI and history."""

    safe_message = "Não foi possível concluir a operação da integração."

    def __init__(self, *args, error_code="", http_status=None, technical_detail="", safe_message=None):
        self.error_code = error_code
        self.http_status = http_status
        self.technical_detail = technical_detail
        if safe_message:
            self.safe_message = safe_message
        if args:
            super().__init__(*args)
        else:
            super().__init__(self.diagnostic_summary())

    def diagnostic_summary(self):
        parts = [self.safe_message]
        if self.error_code:
            parts.append(f"código={self.error_code}")
        if self.technical_detail:
            parts.append(f"detalhe={self.technical_detail}")
        return " | ".join(part for part in parts if part)


class SecretStorageUnavailable(IntegrationError):
    safe_message = "O armazenamento seguro de credenciais não está disponível neste ambiente."


class IntegrationNotConfigured(IntegrationError):
    safe_message = "Configure a integração e as credenciais antes de executar esta operação."


class CMDBAuthenticationError(IntegrationError):
    safe_message = "Falha de autenticação. O servidor CMDB rejeitou as credenciais configuradas."


class CMDBTimeoutError(IntegrationError):
    safe_message = "Tempo limite excedido. O servidor CMDB não respondeu dentro do período configurado."


class CMDBTLSFailure(IntegrationError):
    safe_message = "Falha na validação TLS. Não foi possível validar o certificado apresentado pelo servidor."


class CMDBUnavailableError(IntegrationError):
    safe_message = "Não foi possível alcançar o servidor CMDB."


class CMDBInvalidResponseError(IntegrationError):
    safe_message = "Resposta inválida. O servidor CMDB não retornou o formato esperado."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.http_status == 404:
            self.safe_message = "HTTP 404. Endpoint CMDB não encontrado."


class OTRSAuthenticationError(IntegrationError):
    safe_message = "Falha de autenticação na integração ServiceUp / OTRS."


class OTRSPermissionError(IntegrationError):
    safe_message = "Credencial ServiceUp / OTRS sem permissão para a operação solicitada."


class OTRSRateLimitError(IntegrationError):
    safe_message = "Limite de requisições excedido na API ServiceUp / OTRS (HTTP 429). Tente novamente em instantes."


class OTRSInvalidResponseError(IntegrationError):
    safe_message = "Resposta inválida. A API ServiceUp / OTRS não retornou o formato esperado."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.http_status == 404:
            self.safe_message = "HTTP 404. Endpoint ServiceUp / OTRS não encontrado."


class OTRSCredentialMissingError(IntegrationError):
    safe_message = "Credencial ServiceUp / OTRS ausente. Configure URL, usuário e senha para testar a conexão."


class OTRSCredentialDecryptionError(IntegrationError):
    safe_message = "Falha ao descriptografar a credencial ServiceUp / OTRS neste usuário do Windows. Salve a senha novamente nesta máquina."


class OTRSCredentialInvalidError(IntegrationError):
    safe_message = "A credencial ServiceUp / OTRS descriptografada está vazia ou em formato inválido. Salve a senha novamente."


class OTRSTimeoutError(IntegrationError):
    safe_message = "A conexão com a API ServiceUp / OTRS excedeu o tempo limite."


class OTRSConnectionRefusedError(IntegrationError):
    safe_message = "O servidor ServiceUp / OTRS recusou a conexão."


class OTRSHostUnreachableError(IntegrationError):
    safe_message = "Não foi possível localizar ou alcançar o servidor configurado para o ServiceUp / OTRS."


class OTRSUnavailableError(IntegrationError):
    safe_message = "Servidor ServiceUp / OTRS temporariamente indisponível."


class OTRSDatabaseNotFoundError(IntegrationError):
    safe_message = "O recurso OTRS configurado não existe ou não está acessível para esta credencial."


class OTRSDriverError(IntegrationError):
    safe_message = "Erro inesperado de transporte ao conectar ao ServiceUp / OTRS. Consulte o tipo do erro no registro técnico."


class OTRSDatabaseError(IntegrationError):
    safe_message = "Não foi possível consultar os dados na integração ServiceUp / OTRS."


class OTRSTLSRequiredError(IntegrationError):
    safe_message = "A integração ServiceUp / OTRS exige HTTPS com validação TLS."


class OTRSTLSError(IntegrationError):
    safe_message = "Falha na negociação TLS ou validação de certificado com o servidor ServiceUp / OTRS."


class OTRSTLSCertificateError(OTRSTLSError):
    safe_message = (
        "Falha na validação do certificado TLS do servidor ServiceUp / OTRS."
    )


class OTRSTLSHandshakeError(OTRSTLSError):
    safe_message = (
        "Falha no handshake TLS com o servidor ServiceUp / OTRS."
    )
