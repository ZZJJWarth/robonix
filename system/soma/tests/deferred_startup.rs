// SPDX-License-Identifier: MulanPSL-2.0

use robonix_atlas::{
    client::{AtlasClient, grpc_params},
    contract_registry::ContractRegistry,
    pb::Transport,
    service::{AtlasRegistry, serve_atlas},
};
use robonix_cli::launch::{CMD_ACTIVATE, CMD_INIT, call_driver_cmd};
use robonix_soma::pb::{
    contracts::robonix_lifecycle_driver_server::{
        RobonixLifecycleDriver, RobonixLifecycleDriverServer,
    },
    lifecycle::{DriverRequest, DriverResponse},
};
use std::{
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::net::TcpListener;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{Request, Response, Status};

/// The first INIT waits for a sample. ACTIVATE fails permanently.
struct Driver {
    /// Commands received, including retries.
    calls: Arc<Mutex<Vec<u32>>>,
}

#[tonic::async_trait]
impl RobonixLifecycleDriver for Driver {
    async fn driver(
        &self,
        request: Request<DriverRequest>,
    ) -> Result<Response<DriverResponse>, Status> {
        let mut calls = self.calls.lock().unwrap();
        let command = request.into_inner().command;
        calls.push(command);
        let state = match (command, calls.len()) {
            (CMD_INIT, 1) => "deferred",
            (CMD_INIT, _) => "inactive",
            _ => "error",
        };
        Ok(Response::new(DriverResponse {
            ok: state == "inactive",
            state: state.into(),
            error: if state == "error" {
                "activation failed".into()
            } else {
                String::new()
            },
        }))
    }
}

#[tokio::test]
async fn retries_deferred_init_but_not_failed_activation_and_closes_both_channels() {
    let contracts = ContractRegistry::load_from_capabilities_dir(
        &Path::new(env!("CARGO_MANIFEST_DIR")).join("../../capabilities"),
    )
    .unwrap();
    let registry = Arc::new(AtlasRegistry::with_contracts(contracts));
    let address = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    tokio::spawn(serve_atlas(registry.clone(), address));
    let mut atlas =
        AtlasClient::connect_with_retry(address.to_string(), 50, Duration::from_millis(10))
            .await
            .unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = listener.local_addr().unwrap().to_string();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let driver = Driver {
        calls: calls.clone(),
    };
    tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(RobonixLifecycleDriverServer::new(driver))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );
    let contract = "robonix/lifecycle/driver";
    atlas
        .register_primitive("camera", "robonix/primitive/camera", "")
        .await
        .unwrap();
    atlas
        .declare_capability(
            "camera",
            contract,
            Transport::Grpc,
            &endpoint,
            grpc_params(
                "capabilities/lifecycle/driver.v1.toml",
                "robonix.contracts.RobonixLifecycleDriver",
                "/robonix.contracts.RobonixLifecycleDriver/Driver",
            ),
        )
        .await
        .unwrap();

    let mut run =
        async |cmd| call_driver_cmd(&mut atlas, "camera", contract, cmd, "{}".into(), "soma").await;
    assert_eq!(run(CMD_INIT).await.unwrap(), "inactive");
    let error = run(CMD_ACTIVATE).await.unwrap_err();
    assert!(format!("{error:#}").contains("activation failed"));
    assert_eq!(*calls.lock().unwrap(), [CMD_INIT, CMD_INIT, CMD_ACTIVATE]);
    let snapshot: serde_json::Value =
        serde_json::from_str(&registry.inspect_json().await.unwrap()).unwrap();
    assert!(snapshot["channels"].as_object().unwrap().is_empty());
}
