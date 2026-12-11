from datetime import datetime
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.logger import logger
from fastapi.responses import JSONResponse
from sqlmodel import Session
from src.api.common.constants.services import (
    ServiceContractStatus,
    uses_internal_service_periods,
)
from src.api.services.schemas.service_contract import ServiceContractUpdate
from src.api.services.services.service_contract import ServiceContractService
from src.api.common.utils.database import get_db
from src.api.services.endpoints.service import get_service_service
from src.api.services.endpoints.service_contract import get_service_contract_service
from src.api.services.endpoints.service_period import get_service_period_service
from src.api.services.services import ServiceService
from src.api.services.services.service_service import ServiceService
from src.api.services.services.service_period_service import ServicePeriodService
from src.api.services.services.internal_service_period_service import (
    backfill_internal_service_periods,
    sync_internal_service_period_for_invoice,
)
from src.api.integrations.holded import HoldedClient, HoldedConfig
from src.api.integrations.utils.error_logger import log_integration_error
from src.api.clients.services.client_service import ClientService
from src.api.invoices.services.invoice_service import InvoiceService
from src.api.clients.schemas.client import ClientCreate, ClientExternalIdCreate
from src.api.invoices.schemas.invoice import InvoiceCreate, InvoiceUpdate
from src.api.services.schemas.service import ServiceRead
from src.api.accruals.models.contract_accrual import ContractAccrualStatus

router = APIRouter(prefix="/integrations/holded", tags=["integrations"])


def get_client_service(db: Session = Depends(get_db)):
    return ClientService(db)


def get_invoice_service(db: Session = Depends(get_db)):
    return InvoiceService(db)


def get_holded_client():
    config = HoldedConfig()
    return HoldedClient(config)


def accepted_service(service):
    return str(service.get("accountNum")).startswith("7050") and (
        service.get("name")[0:2] == "ES" or service.get("name")[0:2] == "EU")


def _create_client(contact, client_service):
    try:
        client_data = ClientCreate(
            identifier=contact.get("email"),
            name=contact.get("name", "")
        )
    except Exception as e:
        raise Exception(f"Missing email for contact: {contact.get('id')}.")

    client = client_service.create_client(client_data)

    # Add external ID
    external_id_data = ClientExternalIdCreate(
        system="holded",
        external_id=contact.get("id")
    )

    client_service.add_external_id(client.id, external_id_data)
    return client


# Holded document status: 0 draft, 1 pending, 2 paid, 3 cancelled/annulled
HOLDED_DOCUMENT_STATUS_ANNULLED = 3


def _is_credit_note(document):
    doc_number = document.get("docNumber") or ""
    return doc_number.startswith("CN") and document.get("from", {}).get("docType", "") == "invoice"


def _is_annulled_document(document) -> bool:
    """Holded cancelled/annulled documents must not be imported."""
    try:
        return int(document.get("status")) == HOLDED_DOCUMENT_STATUS_ANNULLED
    except (TypeError, ValueError):
        return False


async def _get_or_create_client(contact_id, client_service, holded_client):
    client = client_service.get_client_by_external_id(
        "holded", contact_id)
    if not client:
        contact = await holded_client.get_contact(contact_id)
        if not contact:
            raise Exception("Contact id not found")
        client = _create_client(contact, client_service)
    return client


def _create_invoice(document, client, invoice_service):
    # Convert to datetime as needed
    invoice_date = datetime.fromtimestamp(
        document.get("date")).date()
    due_date = datetime.fromtimestamp(document.get(
        "dueDate")).date() if document.get("dueDate") else None

    invoice_data = InvoiceCreate(
        external_id=document.get("id"),
        client_id=client.id if client else None,
        invoice_number=document.get("docNumber") or "",
        invoice_date=invoice_date,
        due_date=due_date,
        total_amount=document.get("total", 0.0),
        currency=document.get("currency", "EUR"),
        status=document.get("status", "pending"),
        original_data=document if isinstance(document, dict) else {},
    )

    invoice = invoice_service.create_invoice(invoice_data)
    return invoice

# Get the account identifier from products in Holded documents,
# and get the service from the account external id


def _get_service_from_products(products, service_service: ServiceService) -> ServiceRead:
    service = None
    try:
        service_external_id = products[0].get("account")
        service = service_service.get_service_by_external_id(
            service_external_id)
        if not service:
            raise Exception(f"Service not found: {service_external_id}")
    except Exception as e:
        logger.error(
            f"Error getting service from products: {e}")
    return service


@router.route('/test', methods=['GET'])
async def test_holded_integration(request: Request):
    """
    Test endpoint to verify Holded API integration is working correctly.
    It will attempt to fetch the first page of contacts and documents.
    """
    try:
        # Initialize Holded client
        config = HoldedConfig()
        client = HoldedClient(config)

        # Test contacts endpoint
        contacts_response = await client.list_contacts(page=1, per_page=1)

        # Test documents endpoint
        documents_response = await client.list_documents(starttmp=1648771199, endtmp=1743465599)

        return JSONResponse(content={
            "status": "success",
            "message": "Holded integration is working correctly",
            "data": {
                "contacts": {
                    "total": len(contacts_response),
                },
                "documents": {
                    "total": len(documents_response),
                }
            }
        })

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Holded integration test failed: {str(e)}"
        )


# @router.get("/sync-contacts")
# async def sync_contacts(
#     client_service: ClientService = Depends(get_client_service),
#     holded_client: HoldedClient = Depends(get_holded_client),
#     page: int = 1,
#     per_page: int = 50
# ):
#     """Sync contacts from Holded to the local database"""
#     try:
#         contacts = await holded_client.list_contacts(page=page, per_page=per_page)

#         created_count = 0
#         skipped_count = 0
#         error_count = 0
#         errors = []

#         for contact in contacts:
#             try:
#                 # Check if client already exists by external ID
#                 existing_client = client_service.get_client_by_external_id(
#                     "holded", contact.get("id"))

#                 if existing_client:
#                     skipped_count += 1
#                     continue

#                 # Create new client
#                 if not contact.get("email"):
#                     skipped_count += 1
#                     continue

#                 _create_client(contact, client_service)

#                 created_count += 1

#             except Exception as e:
#                 error_count += 1
#                 errors.append(str(e))

#         return {
#             "success": True,
#             "created": created_count,
#             "skipped": skipped_count,
#             "errors": error_count,
#             "error_details": errors
#         }

#     except Exception as e:
#         raise HTTPException(
#             status_code=500,
#             detail=f"Failed to sync contacts: {str(e)}"
#         )


@router.get("/sync-invoices-and-clients")
async def sync_invoices_and_clients(
    client_service: ClientService = Depends(get_client_service),
    invoice_service: InvoiceService = Depends(get_invoice_service),
    holded_client: HoldedClient = Depends(get_holded_client),
    service_service: ServiceService = Depends(get_service_service),
    service_contract_service: ServiceContractService = Depends(
        get_service_contract_service),
    period_service: ServicePeriodService = Depends(get_service_period_service),
    db: Session = Depends(get_db),
    start_timestamp: Optional[int] = None,
    end_timestamp: Optional[int] = None
):
    """Sync invoices with their respective clients from Holded to the local database"""
    try:
        invoices = await holded_client.list_documents(
            document_type="invoice", starttmp=start_timestamp, endtmp=end_timestamp)
        credit_notes = await holded_client.list_documents(
            document_type="creditnote", starttmp=start_timestamp, endtmp=end_timestamp)
        documents = invoices + credit_notes
        processed_count = 0
        created_count = 0
        updated_count = 0
        skipped_count = 0
        error_count = 0
        errors = []

        for document in documents:
            try:
                document_id = document.get("id")
                logger.info(f"Processing document: {document_id}")

                if not document.get("docNumber"):
                    logger.info(
                        f"Skipping document_id {document_id}: missing docNumber")
                    skipped_count += 1
                    continue

                if _is_annulled_document(document):
                    logger.info(
                        f"Skipping document_id {document_id}: annulled status")
                    skipped_count += 1
                    continue

                # Get client by Holded contact ID
                try:
                    contact_id = document.get("contact")
                    client = await _get_or_create_client(contact_id, client_service, holded_client)
                except Exception as e:
                    logger.error(
                        f"Error getting client for document_id {document_id}: {e}")
                    client_service.db.rollback()
                    raise e

                # Check if invoice already exists
                invoice = invoice_service.get_invoice_by_external_id(
                    document_id)
                new_amount = 0
                invoice_was_created = False
                if not invoice:
                    try:
                        # If the document is a credit note, we need to negate the total amount
                        if _is_credit_note(document):
                            document["total"] = - \
                                abs(float(document.get("total", 0)))
                        invoice = _create_invoice(
                            document, client, invoice_service)
                        new_amount = invoice.total_amount
                        invoice_was_created = True
                    except Exception as e:
                        logger.error(
                            f"Error creating invoice for document_id {document_id}: {e}")
                        invoice_service.db.rollback()
                        raise e

                # Get service by Holded account ID
                service = _get_service_from_products(
                    document.get("products"), service_service)
                if not service:
                    logger.info(
                        f"Service not found. Skipping document_id: {document_id}")
                    skipped_count += 1
                    continue

                uses_internal_periods = bool(
                    getattr(service, "internal_service_periods", False)
                    or uses_internal_service_periods(
                        getattr(service, "account_identifier", None)
                    )
                )

                # Create / resolve service contract
                if uses_internal_periods:
                    # Never reopen CLOSED contracts for internal-period services
                    service_contract = service_contract_service.get_open_service_contract_by_client_and_service(
                        client.id, service.id)
                else:
                    service_contract = service_contract_service.get_service_contract_by_client_and_service(
                        client.id, service.id)

                if not service_contract:
                    try:
                        service_contract = service_contract_service.create_service_contract(
                            client.id, service.id, first_invoice=invoice)
                    except Exception as e:
                        logger.error(
                            f"Error creating service contract for document_id {document_id}: {e}")
                        raise e
                else:
                    if new_amount != 0:
                        service_contract = service_contract_service.update_contract_amount(
                            service_contract.id, new_amount, invoice_id=invoice.id)
                    if not uses_internal_periods:
                        if round(service_contract.contract_amount, 0) > 0 and service_contract.status != ServiceContractStatus.ACTIVE:
                            service_contract_service.update_contract_status(
                                service_contract.id, ServiceContractUpdate(status=ServiceContractStatus.ACTIVE))
                        elif round(service_contract.contract_amount, 0) == 0 and service_contract.status == ServiceContractStatus.ACTIVE:
                            service_contract_service.update_contract_status(
                                service_contract.id, ServiceContractUpdate(status=ServiceContractStatus.CANCELED))
                    elif round(service_contract.contract_amount, 0) > 0 and service_contract.status == ServiceContractStatus.CANCELED:
                        # Keep open (non-CLOSED) contracts ACTIVE when new positive invoices arrive
                        service_contract_service.update_contract_status(
                            service_contract.id, ServiceContractUpdate(status=ServiceContractStatus.ACTIVE))

                # Handle contract accrual updates for new invoices
                # Note: For ACTIVE accruals, the update_contract_amount method now handles this automatically
                # For COMPLETED accruals, we still need to reactivate them manually
                contract_accrual = getattr(
                    service_contract, 'contract_accrual', None)
                if contract_accrual and contract_accrual.accrual_status == ContractAccrualStatus.COMPLETED and new_amount != 0:
                    # Reactivate completed accrual when new invoices arrive
                    contract_accrual.accrual_status = ContractAccrualStatus.ACTIVE
                    contract_accrual.total_amount_to_accrue += invoice.total_amount
                    contract_accrual.remaining_amount_to_accrue += invoice.total_amount
                    service_contract_service.db.add(contract_accrual)
                    service_contract_service.db.commit()

                # Update invoice with service contract id
                invoice_service.update_invoice(invoice.id, InvoiceUpdate(
                    service_contract_id=service_contract.id
                ))

                # Internal services: create/adjust generic 12-month periods from invoices
                if uses_internal_periods and invoice_was_created:
                    sync_internal_service_period_for_invoice(
                        document=document,
                        invoice=invoice,
                        service_contract=service_contract,
                        period_service=period_service,
                        is_credit_note=_is_credit_note(document),
                    )

                processed_count += 1
                if invoice_was_created:
                    created_count += 1
                else:
                    updated_count += 1

            except Exception as e:
                error_count += 1
                errors.append(str(e))
                logging.error(f"Error creating invoice: {e}")

                # Log to integration errors table
                try:
                    log_integration_error(
                        integration_name="holded",
                        operation_type="invoice",
                        external_id=str(document_id),
                        entity_type="invoice",
                        error_message=str(e),
                        error_details={"document_data": document,
                                       "client_id": client.id if client else None},
                        client_id=client.id if client else None,
                        db=invoice_service.db
                    )
                except Exception as log_error:
                    logger.error(
                        f"Failed to log integration error: {log_error}")
        return {
            "success": True,
            "total_received": len(documents),
            "processed": processed_count,
            "created": created_count,
            "updated": updated_count,
            "skipped": skipped_count,
            "errors": error_count,
            "error_details": errors
        }

    except Exception as e:
        # Log the main sync error
        try:
            log_integration_error(
                integration_name="holded",
                operation_type="sync_invoices_and_clients",
                external_id="sync_invoices_and_clients",
                entity_type="sync_operation",
                error_message=str(e),
                error_details={"step": "sync_invoices_and_clients"},
                db=db
            )
        except Exception as log_error:
            logger.error(f"Failed to log integration error: {log_error}")

        raise HTTPException(
            status_code=500,
            detail=f"Failed to sync invoices: {str(e)}"
        )


# @router.get("/sync-invoices")
# async def sync_invoices(
#     client_service: ClientService = Depends(get_client_service),
#     invoice_service: InvoiceService = Depends(get_invoice_service),
#     holded_client: HoldedClient = Depends(get_holded_client),
#     start_timestamp: Optional[int] = None,
#     end_timestamp: Optional[int] = None
# ):
#     """Sync invoices from Holded to the local database"""
#     try:
#         documents = await holded_client.list_documents(starttmp=start_timestamp, endtmp=end_timestamp)

#         created_count = 0
#         skipped_count = 0
#         error_count = 0
#         errors = []

#         for document in documents:
#             try:
#                 # Check if invoice already exists
#                 existing_invoice = invoice_service.get_invoice_by_external_id(
#                     document.get("id"))

#                 if existing_invoice:
#                     skipped_count += 1
#                     continue

#                 # Get client by Holded contact ID
#                 contact_id = document.get("contactId")
#                 client = client_service.get_client_by_external_id(
#                     "holded", contact_id)

#                 # Create invoice
#                 invoice = _create_invoice(document, client, invoice_service)
#                 created_count += 1

#             except Exception as e:
#                 error_count += 1
#                 errors.append(str(e))

#         return {
#             "success": True,
#             "created": created_count,
#             "skipped": skipped_count,
#             "errors": error_count,
#             "error_details": errors
#         }

#     except Exception as e:
#         raise HTTPException(
#             status_code=500,
#             detail=f"Failed to sync invoices: {str(e)}"
#         )


@router.get("/sync-services")
async def sync_services(
    service_service: ServiceService = Depends(get_service_service),
    holded_client: HoldedClient = Depends(get_holded_client),
    db: Session = Depends(get_db),
):
    """Sync services from Holded to the local database"""
    try:
        services = await holded_client.list_income_accounts()
        created_count = 0
        updated_count = 0
        skipped_count = 0
        error_count = 0
        errors = []
        for service in services:
            try:
                account_identifier = str(service.get('accountNum'))
                prefix = str(service.get('name'))[0:2]
                if not accepted_service(service):
                    skipped_count += 1
                    continue
                # Extract the id from the service data
                service_id = service.get('id')

                # Create a new service Pydantic model with external_id
                service_data = {
                    'external_id': service_id,
                    'name': service.get('name'),
                    'description': service.get('description'),
                    'account_identifier': account_identifier,
                    'internal_service_periods': uses_internal_service_periods(account_identifier),
                }

                existing_service = service_service.get_service_by_external_id(
                    service_id)
                if existing_service:
                    service_service.update_service(
                        existing_service.id, service_data)
                    updated_count += 1
                else:
                    service_service.create_service(service_data)
                    created_count += 1
            except Exception as e:
                error_count += 1
                error_msg = str(e)
                errors.append(error_msg)

                # Log the error to our integration error table
                try:
                    log_integration_error(
                        integration_name="holded",
                        operation_type="sync_services",
                        external_id=str(service.get('id', 'unknown')),
                        entity_type="service",
                        error_message=error_msg,
                        error_details={"service_data": service},
                        db=db
                    )
                except Exception as log_error:
                    logger.error(
                        f"Failed to log integration error: {log_error}")

        backfill_stats = backfill_internal_service_periods(db)

        return {
            "success": True,
            "created": created_count,
            "updated": updated_count,
            "skipped": skipped_count,
            "errors": error_count,
            "error_details": errors,
            "internal_periods_backfill": backfill_stats,
        }
    except Exception as e:
        # Log the main sync error
        try:
            log_integration_error(
                integration_name="holded",
                operation_type="sync_services",
                external_id="sync_services",
                entity_type="sync_operation",
                error_message=str(e),
                error_details={"step": "sync_services"},
                db=db
            )
        except Exception as log_error:
            logger.error(f"Failed to log integration error: {log_error}")

        raise HTTPException(
            status_code=500,
            detail=f"Failed to sync services: {str(e)}"
        )
